"""超买超卖评估器 — 基于实时价偏离 5 日线百分比。

口径（与用户最新确认一致）:
  - MA5 = (前 4 个交易日 raw_close + 当日实时价) / 5
  - 偏离 = (last - ma5) / ma5
  - 向上偏离 ≥ overbought_pct → 超买
  - 向下偏离 ≥ oversold_pct → 超卖

注:
  - raw_close 来源: KlineRepository.get_daily(symbol, ...) 的 raw_close 列
  - 跨夜/早盘前 4 个交易日可能不足；不足时返回 None（不评估）
  - 仅评估 A 股标的；ETF/指数不参与
"""
from __future__ import annotations

import logging
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from app.markets import CN_TZ
from app.services.free_realtime import config as fr_config

logger = logging.getLogger(__name__)

# 日线 raw_close 当日缓存: (id(repository), symbol) -> (date, closes)。
# 日线数据一天内不变，evaluate 每 tick（默认 6s）都会调用，无缓存时
# 每标的每 tick 扫一次 parquet。键带 repository 身份，隔离测试中的 fake repo。
_closes_cache: dict[tuple[int, str], tuple] = {}
# 日K新鲜度容差（工作日）：最近收盘日距今超过该工作日数视为陈旧数据，跳过评估。
# 用工作日而非自然日：长假期间没有新交易日，节前最后收盘价本就是最新有效价，
# 旧的自然日 7 天口径（国庆/春节跨越 8~15 自然日）会在长假后首个交易日误杀全部
# 标的（静默无信号）。12 个工作日覆盖最长法定假期；停牌超 2.5 周才跳过，
# 符合「宁可跳过不用旧基准」的保守原则。
_STALE_CLOSE_TOLERANCE_BUSINESS_DAYS = 12
# 除权/除息检测阈值：实时源的昨收(prev_close) 与日K未复权的最近收盘(raw_close)
# 理论应相等（同一交易日收盘价）。A 股单日涨跌幅上限 20%，差异严格超过 20%
# 只能是除权除息或数据源口径不一致——此时 MA5 基准被污染，跳过评估。
_XDXR_GAP_THRESHOLD = 0.20
# 日K缓存 TTL（秒）：超过后回源重读。防止日K盘中被同步任务更新后
# 仍用陈旧收盘价合成 MA5（实测 -16.2% vs 正确 -8.3%）。
_CLOSES_CACHE_TTL_SEC = 600


def _business_days_between(start: date, end: date) -> int:
    """统计 (start, end] 区间的工作日数（周一~周五，不含法定节假日调整）。"""
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


def is_a_stock_candidate(symbol: str) -> bool:
    """仅 A 股个股（不含 ETF/指数）。"""
    from app.data_providers.free_realtime.schemas import infer_asset_type

    try:
        if not symbol.endswith((".SH", ".SZ", ".BJ")):
            return False
        return infer_asset_type(symbol) == "stock"
    except Exception:
        return False


@dataclass
class OverboughtSignal:
    symbol: str
    name: str
    ts_ms: int
    last_price: float
    ma5: float
    deviation_pct: float   # 正=超买方向, 负=超卖方向
    direction: str          # "overbought" / "oversold"
    threshold_pct: float
    # MA5 计算依据：最近 4 个交易日 raw_close（升序）+ 当日实时价 = MA5。
    # 带默认值保持旧构造点（含测试）兼容；前端详情弹窗与群推送用它展示完整算式。
    prev_closes: list[float] = field(default_factory=list)


def _load_recent_closes(
    repository, symbol: str, n: int = 4, as_of: date | None = None
) -> list[float]:
    """从仓库取 as_of 之前最近 n 个交易日的 raw_close（不含 as_of 当日）。

    as_of 缺省为真实今天；mock 回放传入回放交易日，日线查询与新鲜度校验
    都以该日为截止，避免引用回放日之后的未来数据。带 TTL 缓存 + 新鲜度校验。

    缓存格式: (as_of, closes, last_date, written_ts)。
    日K可能在盘中被同步任务更新（手动同步 / pipeline），旧缓存会让 MA5
    一直用陈旧收盘价（实测：缓存 460 档 vs 磁盘 420 档 → 偏离 -16.2% vs -8.3%）。
    因此缓存命中超过 TTL（10 分钟）后回源校验最新日期，日期前移即失效重载。
    """
    now = datetime.now(CN_TZ)
    today = as_of or now.date()
    cache_key = (id(repository), symbol)
    cached = _closes_cache.get(cache_key)
    if (
        cached
        and cached[0] == today
        and (now.timestamp() - cached[3]) < _CLOSES_CACHE_TTL_SEC
    ):
        # 注意：缓存里存的是完整收盘序列(按日期升序)，必须取【最后 n 个】即最近
        # n 个交易日。历史 bug 写成 cached[1][:n]（取最旧 n 个）→ 首次回源算对，
        # 之后 TTL(10min) 内每次缓存命中都用最早 4 天基准（实测 MA5 443.74 →
        # 418.04），表现为"重启后短暂正确、随后一直错、刷新又对"。
        return cached[1][-n:]
    end = today - timedelta(days=1)
    start = end - timedelta(days=15)  # 多取一些防止停牌
    try:
        # 同时读 raw_close 与 close：分区 parquet 若缺 raw_close 列，扫描时
        # missing_columns="insert" 会用 null 填充（见 app/parquet.py）。若只过滤
        # 掉 null，最近几天会被静默丢弃、退回到更早的窗口 → MA5 基准错几天到一周
        # （实测用户截图：图上日K到 12-18，评估 MA5 却用 12-07~12-10）。
        # 因此 raw_close 缺失/为 0 时回退用同一行 close（前复权价），保证取到的
        # 仍是最近 n 个交易日；前复权价与未复权价对 MA5 偏离影响有限（比例缩放），
        # 远好于退回陈旧窗口。
        df: pl.DataFrame = repository.get_daily(
            symbol, start, end, columns=["date", "raw_close", "close"]
        )
    except Exception as e:
        logger.warning("overbought_oversold load %s failed: %s", symbol, e)
        return cached[1][-n:] if cached and cached[0] == today else []
    if df.is_empty() or "date" not in df.columns:
        return cached[1][-n:] if cached and cached[0] == today else []
    # 新鲜度校验：最近收盘日距今不得超过容差（停牌股宁可跳过也不给错信号）
    sorted_df = df.sort("date")
    # 严格的 as-of 截止：只接受 < as_of 的日线（即使仓库未按 end 截断，
    # 回放历史日期时也不会混入回放日及之后的未来收盘）
    keep_idx: list[int] = []
    keep_dates: list[date] = []
    for i, dv in enumerate(sorted_df["date"].to_list()):
        try:
            dd = dv if isinstance(dv, date) else date.fromisoformat(str(dv)[:10])
        except (ValueError, TypeError):
            continue
        if dd < today:
            keep_idx.append(i)
            keep_dates.append(dd)
    if not keep_idx:
        return []
    if len(keep_idx) != sorted_df.height:
        sorted_df = sorted_df[keep_idx]
    last_d = keep_dates[-1]
    if _business_days_between(last_d, today) > _STALE_CLOSE_TOLERANCE_BUSINESS_DAYS:
        logger.info(
            "overbought_oversold skip %s: daily kline stale (last=%s, today=%s)",
            symbol, last_d, today,
        )
        return []

    raw_vals = sorted_df["raw_close"].to_list() if "raw_close" in sorted_df.columns else [None] * sorted_df.height
    close_vals = sorted_df["close"].to_list() if "close" in sorted_df.columns else [None] * sorted_df.height
    closes: list[float] = []
    fallback_cnt = 0
    for raw_v, close_v in zip(raw_vals, close_vals, strict=True):
        v: float | None = None
        if raw_v is not None and float(raw_v) > 0:
            v = float(raw_v)
        elif close_v is not None and float(close_v) > 0:
            v = float(close_v)
            fallback_cnt += 1
        if v is not None and v > 0:
            closes.append(v)
    if fallback_cnt:
        logger.warning(
            "overbought_oversold %s: %d/%d 日 raw_close 缺失, 回退 close(前复权) 作 MA5 基准",
            symbol, fallback_cnt, sorted_df.height,
        )
    if closes:
        _closes_cache[cache_key] = (today, closes, last_d, now.timestamp())
    return closes[-n:]


def evaluate(
    df: pl.DataFrame,
    repository,
    name_map: dict[str, str] | None = None,
    max_quote_age_sec: float | None = None,
    now_ms: int | None = None,
) -> list[OverboughtSignal]:
    """对一批实时报价评估超买超卖规则。

    Args:
        df: FREE_REALTIME_SCHEMA DataFrame
        repository: KlineRepository（用于取最近 N 日 raw_close）
        name_map: 可选的 symbol→name 映射；缺省用 df 的 name 列
        max_quote_age_sec: 报价最大陈旧秒数；None 表示不校验（兼容 mock 虚拟时钟）。
            超过该值或时间戳异常（未来时间）的报价跳过，避免基于旧价推送信号。
        now_ms: 校验基准时刻（毫秒）；None 用当前真实时间。测试可注入固定值。

    Returns:
        命中超买/超卖规则的信号列表。
    """
    if df.is_empty():
        return []
    # 模块总开关提前早退，避免白算阈值表/disabled 集合
    if not fr_config.get_module_enabled("overbought_oversold"):
        return []
    # 全局阈值作为兜底默认；个股 overbought_pct/oversold_pct 优先覆盖
    default_ob = fr_config.get_overbought_pct()
    default_os = fr_config.get_oversold_pct()
    # 个股阈值表：symbol -> (overbought_pct, oversold_pct)
    per_symbol: dict[str, tuple[float, float]] = {}
    for it in fr_config.list_overbought_symbols():
        ob = it.get("overbought_pct")
        os_ = it.get("oversold_pct")
        per_symbol[it["symbol"]] = (
            float(ob) if ob is not None else default_ob,
            float(os_) if os_ is not None else default_os,
        )
    # 停用集合 = per-symbol preference 键 + 超买超卖清单内 enabled=False 的标的。
    # 两者必须合并：页面"停止"按钮写的是清单 enabled 标志（_OB_KEY），
    # 而 list_disabled_symbols 读的是另一套 per-symbol preference 键，历史上只查后者
    # 导致清单里停用的标的（含持仓T/自选股流入的）仍被评估并推飞书。
    disabled = set(fr_config.list_disabled_symbols("overbought_oversold"))
    disabled.update(
        it["symbol"] for it in fr_config.list_overbought_symbols() if not it.get("enabled", True)
    )

    out: list[OverboughtSignal] = []
    base_ms = now_ms if now_ms is not None else int(_time.time() * 1000)
    for row in df.iter_rows(named=True):
        symbol = str(row.get("symbol") or "")
        if not is_a_stock_candidate(symbol):
            continue
        if symbol in disabled:
            continue
        last = row.get("last_price")
        ts_ms = int(row.get("ts_ms") or 0)
        if last is None or last <= 0:
            continue
        # 报价新鲜度校验：ts_ms 缺失、指向未来（虚拟时钟/时钟漂移）或
        # 距今超过阈值（节假日误抓快照 / store 旧 tick）→ 跳过，避免基于旧价告警。
        if max_quote_age_sec is not None:
            if ts_ms <= 0 or ts_ms > base_ms + 5000:
                continue
            if (base_ms - ts_ms) / 1000.0 > max_quote_age_sec:
                logger.info(
                    "overbought_oversold skip %s: stale quote age=%.1fs",
                    symbol, (base_ms - ts_ms) / 1000.0,
                )
                continue
        # 历史均线口径跟随行情所属交易日: mock 回放 18 号时最近 4 日
        # 只用 18 号之前的数据, 不引用 21 号等未来收盘。
        as_of: date | None = None
        if ts_ms > 0:
            try:
                as_of = datetime.fromtimestamp(ts_ms / 1000, CN_TZ).date()
            except (OSError, OverflowError, ValueError):
                as_of = None
        closes = _load_recent_closes(repository, symbol, 4, as_of=as_of)
        if len(closes) < 4:
            continue
        # 除权/除息检测：实时源昨收(prev_close) 与日K未复权最近收盘(raw_close)
        # 理论应相等（同一交易日收盘）。差异 > 20%（超过 A 股单日涨跌幅上限）
        # 说明发生除权除息、日K基准未复权 → MA5 被污染，跳过该标的。
        prev_close = row.get("prev_close")
        if (
            prev_close and prev_close > 0 and closes[-1] > 0
            and abs(float(prev_close) - closes[-1]) / closes[-1] > _XDXR_GAP_THRESHOLD
        ):
            logger.info(
                "overbought_oversold skip %s: possible xdxr (prev_close=%.2f, raw_close=%.2f)",
                symbol, float(prev_close), closes[-1],
            )
            continue
        ma5 = (sum(closes) + float(last)) / 5.0
        if ma5 <= 0:
            continue
        deviation = (float(last) - ma5) / ma5 * 100.0  # 百分比
        name = (name_map or {}).get(symbol) or str(row.get("name") or symbol)
        # 个股阈值优先；不在个股清单里的标的用全局默认（兼容持仓T/自选股流入的标的）
        overbought, oversold = per_symbol.get(symbol, (default_ob, default_os))
        if deviation >= overbought:
            out.append(OverboughtSignal(
                symbol=symbol, name=name, ts_ms=ts_ms,
                last_price=float(last), ma5=ma5,
                deviation_pct=deviation, direction="overbought",
                threshold_pct=overbought, prev_closes=closes,
            ))
        elif -deviation >= oversold:
            out.append(OverboughtSignal(
                symbol=symbol, name=name, ts_ms=ts_ms,
                last_price=float(last), ma5=ma5,
                deviation_pct=deviation, direction="oversold",
                threshold_pct=oversold, prev_closes=closes,
            ))
    return out


def ma5_formula(sig: OverboughtSignal) -> str:
    """MA5 完整算式：前4日收盘 + 当日实时价。

    供群推送和前端详情弹窗共用，避免两处口径不一致。空 prev_closes
    （旧数据/测试构造）时退化为只展示已聚合值。
    """
    if not sig.prev_closes:
        return f"MA5 {sig.ma5:.2f}"
    prev = "+".join(f"{c:.2f}" for c in sig.prev_closes)
    return f"({prev}+{sig.last_price:.2f})/5={sig.ma5:.2f}"


def to_dict(sig: OverboughtSignal) -> dict[str, Any]:
    return {
        "symbol": sig.symbol,
        "name": sig.name,
        "ts_ms": sig.ts_ms,
        "last_price": sig.last_price,
        "ma5": sig.ma5,
        "deviation_pct": sig.deviation_pct,
        "direction": sig.direction,
        "threshold_pct": sig.threshold_pct,
        "prev_closes": list(sig.prev_closes),
        "ma5_formula": ma5_formula(sig),
    }
