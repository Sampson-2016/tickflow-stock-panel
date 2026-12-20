"""单位与派生字段归一.

上游四家的单位/口径互不相同, 全部在这里收敛:

=========  ==================  ==================  ==================
字段        腾讯                新浪                同花顺
=========  ==================  ==================  ==================
成交量      手                  股                  股
成交额      万元                元                  元
涨跌幅      百分数(1.25)        需自算              需自算
=========  ==================  ==================  ==================

东财 ``fltt=2`` 时已经是真实单位(成交额元/涨跌幅百分数).
"""
from __future__ import annotations

import math

from app.custom.hotlist.contracts import FreeQuote

_NULL_TOKENS = {"", "-", "--", "None", "none", "null", "NaN"}


def to_float(value: object) -> float | None:
    """宽松解析浮点. 空值/非法值/NaN/Inf 一律返回 None."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
    else:
        text = str(value).strip()
        if text in _NULL_TOKENS:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def to_int(value: object) -> int | None:
    num = to_float(value)
    return None if num is None else int(num)


def pct_to_ratio(value: object) -> float | None:
    """百分数转小数制: 1.25 -> 0.0125."""
    num = to_float(value)
    return None if num is None else num / 100.0


def shares_to_lots(value: object) -> int | None:
    """股转手: 5768593 股 -> 57686 手(四舍五入, 与腾讯口径一致)."""
    num = to_float(value)
    return None if num is None else round(num / 100)


def lots_to_shares(value: object) -> int | None:
    """手转股."""
    num = to_float(value)
    return None if num is None else int(num * 100)


def wan_to_yuan(value: object) -> float | None:
    """万元转元: 767722 万元 -> 7677220000 元."""
    num = to_float(value)
    return None if num is None else num * 1e4


def _safe_div(numerator: float, denominator: float) -> float:
    if not denominator:
        return 0.0
    return numerator / denominator


def build_quote(
    *,
    symbol: str,
    source: str,
    name: str | None,
    last_price: float | None,
    prev_close: float | None,
    open_price: float | None,
    high: float | None,
    low: float | None,
    volume_lots: int | None,
    amount_yuan: float | None,
    change_pct_ratio: float | None = None,
    change_amount: float | None = None,
    amplitude_ratio: float | None = None,
    turnover_ratio: float | None = None,
    quote_ts_ms: int = 0,
    bid_prices: tuple[float, ...] = (),
    bid_volumes: tuple[int, ...] = (),
    ask_prices: tuple[float, ...] = (),
    ask_volumes: tuple[int, ...] = (),
    data_date: str | None = None,
) -> FreeQuote:
    """组装标准快照, 缺失的派生字段按 现价/昨收 兜底计算.

    兜底而非报错: 上游个别源(同花顺)不提供涨跌幅/振幅/换手率, 由本地算比直接
    丢字段更可用. 但**价格类字段缺失会被调用方判定为无效行并丢弃**.
    """
    last = last_price if last_price is not None else 0.0
    prev = prev_close if prev_close is not None else 0.0

    if change_amount is None and prev:
        change_amount = last - prev
    if change_pct_ratio is None and prev:
        change_pct_ratio = (last - prev) / prev
    if amplitude_ratio is None and prev:
        high_v = high if high is not None else last
        low_v = low if low is not None else last
        amplitude_ratio = (high_v - low_v) / prev

    return FreeQuote(
        symbol=symbol,
        name=name or None,
        last_price=last,
        prev_close=prev,
        open=open_price if open_price is not None else 0.0,
        high=high if high is not None else 0.0,
        low=low if low is not None else 0.0,
        volume=int(volume_lots or 0),
        amount=float(amount_yuan or 0.0),
        change_pct=float(change_pct_ratio or 0.0),
        change_amount=float(change_amount or 0.0),
        amplitude=float(amplitude_ratio or 0.0),
        turnover_rate=float(turnover_ratio or 0.0),
        quote_ts=int(quote_ts_ms),
        source=source,
        bid_prices=bid_prices,
        bid_volumes=bid_volumes,
        ask_prices=ask_prices,
        ask_volumes=ask_volumes,
        data_date=data_date,
    )


def has_price(quote: FreeQuote) -> bool:
    """判断一行快照是否有效. 无价格的行(停牌/接口占位)应被丢弃."""
    return quote.last_price > 0 and quote.prev_close > 0
