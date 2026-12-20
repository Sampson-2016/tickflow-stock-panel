"""热榜数据源: 榜单定义与响应解析(纯函数, 不触网)。

上游端点(2026-12-19 本机实测):

* 同花顺股票榜 ``GET https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock``
  参数 ``stock_type=a&type=hour|day&list_type=normal``
* 同花顺概念板块榜 ``GET .../hot_list/v1/plate?type=concept``
* 东方财富人气榜 ``POST https://emappdata.eastmoney.com/stockrank/getAllCurrentList``
* 雪球热股榜 ``GET https://stock.xueqiu.com/v5/stock/hot_stock/list.json``(需登录态)

单位: 同花顺/雪球的涨跌幅字段是**百分数**(10.0211 = +10.02%), 解析时统一换算成
小数制, 与项目实时行情契约一致; 换算只在这一处发生。

失败约定: 任何不可用响应(错误码、空榜、字段缺失、代码非法)一律抛
:class:`HotListFetchError`, 不允许返回空榜单 —— 否则"源挂了"会被当成"今天没热度"。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.custom.hotlist.model import HotList, HotListItem, PlateItem
from app.custom.hotlist.symbols import detect_exchange, split_symbol, to_dotted


class HotListFetchError(RuntimeError):
    """热榜源请求或解析失败。"""


@dataclass(frozen=True)
class ListSpec:
    """一个参与聚合的榜单。"""

    key: str
    name: str
    source: str
    weight: float
    kind: str  # ths_day / ths_hour / em / xq


#: 权重与原页面一致: 同花顺 24h 40%、东财 40%、同花顺 1h 10%、雪球 10%。
LIST_SPECS: tuple[ListSpec, ...] = (
    ListSpec("ths_h24", "同花顺人气·24小时", "同花顺", 0.4, "ths_day"),
    ListSpec("ths_h1", "同花顺人气·1小时", "同花顺", 0.1, "ths_hour"),
    ListSpec("em", "东方财富人气榜", "东方财富", 0.4, "em"),
    ListSpec("xq", "雪球热股榜", "雪球", 0.1, "xq"),
)


@dataclass(frozen=True)
class EmRankRow:
    """东财人气榜原始行(只有代码与名次, 名称/涨跌幅需另行补全)。"""

    symbol: str
    rank: int
    rank_chg: int | None


# ── 字段工具 ──────────────────────────────────────────────────────────


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any, default: int | None = None) -> int | None:
    number = _to_float(value)
    return default if number is None else int(number)


def _pct_to_ratio(value: Any) -> float | None:
    """上游百分数 → 内部小数制。"""
    number = _to_float(value)
    return None if number is None else number / 100.0


def _symbol_from_code(code: Any) -> str | None:
    """同花顺 6 位代码 → 项目内部格式 ``600418.SH``。"""
    text = str(code or "").strip()
    if len(text) != 6 or not text.isdigit():
        return None
    try:
        return to_dotted(text, detect_exchange(text))
    except ValueError:
        return None


def _symbol_from_prefixed(code: Any) -> str | None:
    """``SH600418`` / ``SZ002467`` → ``600418.SH``。"""
    text = str(code or "").strip()
    if not text:
        return None
    try:
        return to_dotted(*split_symbol(text))
    except ValueError:
        return None


def _ths_rows(payload: Any, field_name: str, label: str) -> list[dict]:
    if not isinstance(payload, dict):
        raise HotListFetchError(f"{label} 响应不是对象")
    if payload.get("status_code") != 0:
        raise HotListFetchError(f"{label} 返回错误: {payload.get('status_msg')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise HotListFetchError(f"{label} 响应缺少 data")
    rows = data.get(field_name)
    if not isinstance(rows, list) or not rows:
        raise HotListFetchError(f"{label} 返回空榜")
    return rows


# ── 同花顺 ────────────────────────────────────────────────────────────


def parse_ths_stock(payload: Any, *, key: str, name: str, weight: float) -> HotList:
    """解析同花顺股票人气榜。"""
    rows = _ths_rows(payload, "stock_list", "同花顺人气榜")
    items: list[HotListItem] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        symbol = _symbol_from_code(row.get("code"))
        if symbol is None:
            continue
        tag = row.get("tag") if isinstance(row.get("tag"), dict) else {}
        concepts = tuple(
            text
            for text in (str(c).strip() for c in (tag.get("concept_tag") or []))
            if text
        )
        items.append(
            HotListItem(
                rank=_to_int(row.get("order"), index + 1) or index + 1,
                symbol=symbol,
                name=str(row.get("name") or "").strip(),
                change_pct=_pct_to_ratio(row.get("rise_and_fall")),
                heat=_to_float(row.get("rate")),
                rank_chg=_to_int(row.get("hot_rank_chg")),
                concepts=concepts,
                popularity=str(tag.get("popularity_tag") or "").replace("\n", "").strip(),
            )
        )
    if not items:
        raise HotListFetchError("同花顺人气榜没有可用行")
    return HotList(key=key, name=name, source="同花顺", weight=weight, items=tuple(items))


def parse_ths_plate(payload: Any) -> list[PlateItem]:
    """解析同花顺概念板块热度榜。"""
    rows = _ths_rows(payload, "plate_list", "同花顺概念板块榜")
    plates: list[PlateItem] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        plates.append(
            PlateItem(
                rank=_to_int(row.get("order"), index + 1) or index + 1,
                code=str(row.get("code") or "").strip(),
                name=name,
                change_pct=_pct_to_ratio(row.get("rise_and_fall")),
                hot_tag=str(row.get("hot_tag") or "").strip(),
                tag=str(row.get("tag") or "").strip(),
                heat=_to_float(row.get("rate")),
            )
        )
    if not plates:
        raise HotListFetchError("同花顺概念板块榜没有可用行")
    return plates


# ── 东方财富 ──────────────────────────────────────────────────────────


def parse_em_rank(payload: Any) -> list[EmRankRow]:
    """解析东财人气榜(仅代码与名次)。"""
    if not isinstance(payload, dict):
        raise HotListFetchError("东财人气榜响应不是对象")
    if payload.get("status") != 0:
        raise HotListFetchError(f"东财人气榜返回错误: {payload.get('message')}")
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        raise HotListFetchError("东财人气榜返回空榜")
    out: list[EmRankRow] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = _symbol_from_prefixed(row.get("sc"))
        rank = _to_int(row.get("rk"))
        if symbol is None or rank is None:
            continue
        out.append(EmRankRow(symbol=symbol, rank=rank, rank_chg=_to_int(row.get("hisRc"))))
    if not out:
        raise HotListFetchError("东财人气榜没有可用行")
    return out


# ── 雪球 ──────────────────────────────────────────────────────────────


def parse_xq_hot(payload: Any, *, key: str, name: str, weight: float) -> HotList:
    """解析雪球热股榜。广告位(``ad``)不占名次。"""
    if not isinstance(payload, dict):
        raise HotListFetchError("雪球热股榜响应不是对象")
    if payload.get("error_code") or payload.get("error_description"):
        raise HotListFetchError(f"雪球热股榜返回错误: {payload.get('error_description')}")
    data = payload.get("data")
    rows = data.get("items") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise HotListFetchError("雪球热股榜返回空榜")

    items: list[HotListItem] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("ad"):
            continue
        symbol = _symbol_from_prefixed(row.get("code"))
        if symbol is None:
            continue
        items.append(
            HotListItem(
                rank=len(items) + 1,
                symbol=symbol,
                name=str(row.get("name") or "").strip(),
                change_pct=_pct_to_ratio(row.get("percent")),
                heat=_to_float(row.get("value")),
            )
        )
    if not items:
        raise HotListFetchError("雪球热股榜没有可用行")
    return HotList(key=key, name=name, source="雪球", weight=weight, items=tuple(items))
