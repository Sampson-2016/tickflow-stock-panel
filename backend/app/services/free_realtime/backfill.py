"""盘中新增标的的当日分时历史补全。

问题: 免费实时分时落盘只从「标的被调度器订阅之后」开始记录; 盘中新加一只股票
(持仓T / 自选 / 多股同列组合) 时, 图上只有加入时刻之后的一段, 前面是空的。

做法: 首次读取某标的当日分时时, 若存储里最早一条 tick 明显晚于开盘(说明中途才加入),
用 replay 的真实分钟 bar 重建缺失的「开盘 → 最早 tick 之前」历史点补进 parquet:
  - 与实时落盘同口径: 1 分钟尾对齐时间戳、累计成交量(手)/成交额(元)、
    prev_close 取存储已有行优先; change_pct 为小数制;
  - 只补最早实时行之前的缺口 (end_ms <= earliest_ts_ms), 不覆盖/不重复叠加已有实时行;
  - 只写 parquet (RealtimeStore.merge_history), 不动内存最新窗口;
  - 失败/无源按冷却时间节流, 避免每次轮询都打外部源。

数据源: A 股 (腾讯 1 分) / 港股 (腾讯当日分钟分时) / 美股 (腾讯美股分钟分时,
覆盖 09:30 起常规时段) 均可补齐当日开盘前缀; 若某源不可达或该标的无外部源,
则只能从自身实时落盘重建, 无法补全。
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any

import polars as pl

from app.data_providers.free_realtime import replay
from app.data_providers.free_realtime.schemas import (
    FREE_REALTIME_COLUMNS,
    FREE_REALTIME_SCHEMA,
    infer_asset_type,
)
from app.markets import CN_TZ, current_trade_date, market_of
from app.services.free_realtime.store import RealtimeStore

logger = logging.getLogger(__name__)

BACKFILL_SOURCE = "backfill"
# 最早 tick 落在这个窗口内视为「开盘就在跟」, 无需补全也不打外部源
# (开盘 09:30/美东 04:00; 集合竞价首笔约在开盘前 5-10 分钟, 落在开盘后 5 分钟内)
_OPEN_GRACE_MS = 5 * 60 * 1000
# 同标的同交易日尝试冷却: 成功/无需补全 1 小时; 无源/失败 15 分钟后再试
_COOLDOWN_DONE_SEC = 3600.0
_COOLDOWN_MISS_SEC = 900.0

_lock = threading.Lock()
# (symbol, date_str) -> 冷却截止时刻 (time.time())
_attempts: dict[tuple[str, str], float] = {}
# 正在补全的 key, 防止并发请求重复拉取
_inflight: set[tuple[str, str]] = set()


def _bar_end_ms(symbol: str, date_str: str, minute: int) -> int:
    """分钟 bar 的结束时间戳 (毫秒)。

    A 股/港股: m 为当地(北京/香港, UTC+8)日内分钟;
    美股: m 为相对美东 04:00 日界的分钟 (1..1440), 与 replay 口径一致。
    """
    if market_of(symbol) == "us":
        start = replay._us_day_start_et(date_str)  # noqa: SLF001
        return int((start + timedelta(minutes=int(minute))).timestamp() * 1000)
    base = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=CN_TZ)
    return int((base + timedelta(minutes=int(minute))).timestamp() * 1000)


def _session_open_ms(symbol: str, date_str: str) -> int:
    """该市场当日「开始有分钟数据」的大致时刻 (用于快速跳过无需补全的标的)。"""
    if market_of(symbol) == "us":
        return int(replay._us_day_start_et(date_str).timestamp() * 1000)  # noqa: SLF001
    base = datetime.combine(date.fromisoformat(date_str), dt_time(9, 30), tzinfo=CN_TZ)
    return int(base.timestamp() * 1000)


def _build_rows(
    symbol: str,
    date_str: str,
    day: dict[str, Any],
    cutoff_ms: int,
    now_ms: int,
    existing: pl.DataFrame | None,
) -> list[dict[str, Any]]:
    """把 replay day 的分钟 bar 转成 RealtimeStore 行 (仅保留 end_ms <= cutoff)。"""
    bars = day.get("bars") or []
    if not bars:
        return []
    name = ""
    asset_type = infer_asset_type(symbol)
    existing_prev_close: float | None = None
    if existing is not None and not existing.is_empty():
        try:
            first = existing.row(0, named=True)
            name = str(first.get("name") or "")
            asset_type = str(first.get("asset_type") or asset_type)
            pc = first.get("prev_close")
            if pc is not None and float(pc) > 0:
                existing_prev_close = float(pc)
        except Exception:  # noqa: BLE001
            pass
    prev_close = existing_prev_close
    if prev_close is None:
        raw_pc = day.get("pre_close")
        try:
            if raw_pc is not None and float(raw_pc) > 0:
                prev_close = float(raw_pc)
        except (TypeError, ValueError):
            prev_close = None
    if prev_close is None:
        prev_close = 0.0

    trade_date = date.fromisoformat(date_str)
    rows: list[dict[str, Any]] = []
    cum_v = 0.0
    cum_amt = 0.0
    day_open: float | None = None
    high: float | None = None
    low: float | None = None
    for b in bars:
        try:
            c = float(b.get("c") or 0)
            m = int(b.get("m") or 0)
        except (TypeError, ValueError):
            continue
        if c <= 0 or m <= 0:
            continue
        end_ms = _bar_end_ms(symbol, date_str, m)
        if end_ms <= 0 or end_ms > now_ms or end_ms > cutoff_ms:
            continue
        o = float(b.get("o") or c)
        h = float(b.get("h") or c)
        lo = float(b.get("l") or c)
        if day_open is None:
            day_open = o
            high = h
            low = lo
        else:
            if h > high:
                high = h
            if lo < low:
                low = lo
        try:
            cum_v += float(b.get("v") or 0)
            cum_amt += float(b.get("amt") or 0)
        except (TypeError, ValueError):
            pass
        rows.append({
            "symbol": symbol,
            "name": name,
            "asset_type": asset_type,
            "last_price": c,
            "open": day_open,
            "prev_close": prev_close,
            "high": high,
            "low": low,
            "change_pct": (c / prev_close - 1.0) if prev_close > 0 else 0.0,
            "volume": cum_v,
            "amount": cum_amt,
            "bid1_price": None,
            "ask1_price": None,
            "bid1_volume": None,
            "ask1_volume": None,
            "source": BACKFILL_SOURCE,
            "ts_ms": int(end_ms),
            "trade_date": trade_date,
        })
    return rows


def _default_store() -> RealtimeStore:
    from app.services.free_realtime.scheduler import FreeRealtimeScheduler

    return FreeRealtimeScheduler.get_instance().store()


def ensure_intraday_history(
    symbol: str,
    trade_date: date | None = None,
    *,
    kind: str = "real",
    existing: pl.DataFrame | None = None,
    store: RealtimeStore | None = None,
) -> dict[str, Any]:
    """确保 symbol 当日实时分时包含开盘以来的历史 (只补最早 tick 之前的部分)。

    返回 {"status": "ok"|"skipped"|"cooldown"|"busy"|"no_source"|"disabled", "added": n}。
    永不抛异常 (补全失败不影响分时读取主链路)。
    """
    if kind != "real":
        return {"status": "disabled", "added": 0}
    sym = symbol.strip().upper()
    if not sym or "." not in sym:
        return {"status": "skipped", "added": 0}
    try:
        trade_date = trade_date or current_trade_date(sym)
        today_for_symbol = current_trade_date(sym)
        if trade_date != today_for_symbol:
            return {"status": "skipped", "added": 0}
        date_str = trade_date.isoformat()
        now_ms = int(time.time() * 1000)
        key = (sym, date_str)
        now_ts = time.time()
        with _lock:
            if key in _inflight:
                return {"status": "busy", "added": 0}
            until = _attempts.get(key, 0.0)
            if now_ts < until:
                return {"status": "cooldown", "added": 0}
            _inflight.add(key)
        try:
            st = store or _default_store()
            ex = existing if existing is not None else st.list_day(sym, trade_date, kind=kind)
            if ex is not None and not ex.is_empty() and "ts_ms" in ex.columns:
                try:
                    earliest_ms = int(ex["ts_ms"].min())
                except Exception:  # noqa: BLE001
                    earliest_ms = 0
            else:
                earliest_ms = 0
            # 开盘就在跟 (或已有更早数据): 无需补全, 也不打外部源
            if earliest_ms > 0 and earliest_ms <= _session_open_ms(sym, date_str) + _OPEN_GRACE_MS:
                with _lock:
                    _attempts[key] = now_ts + _COOLDOWN_DONE_SEC
                return {"status": "skipped", "added": 0}
            cutoff_ms = earliest_ms if earliest_ms > 0 else now_ms
            day = replay.fetch_minute_bars(sym, date_str, use_cache=False)
            if not day or not day.get("bars"):
                with _lock:
                    _attempts[key] = now_ts + _COOLDOWN_MISS_SEC
                return {"status": "no_source", "added": 0}
            rows = _build_rows(sym, date_str, day, cutoff_ms, now_ms, ex)
            if not rows:
                with _lock:
                    _attempts[key] = now_ts + _COOLDOWN_DONE_SEC
                return {"status": "skipped", "added": 0}
            df = (
                pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)
                .select(FREE_REALTIME_COLUMNS)
                .sort("ts_ms")
            )
            added = st.merge_history(df, kind=kind)
            with _lock:
                _attempts[key] = now_ts + _COOLDOWN_DONE_SEC
            if added > 0:
                logger.info(
                    "free_realtime backfill: %s %s 补全 %d 根分钟历史 (source=%s)",
                    sym, date_str, added, day.get("source") or "",
                )
            return {"status": "ok", "added": added}
        finally:
            with _lock:
                _inflight.discard(key)
    except Exception as e:  # noqa: BLE001
        logger.warning("free_realtime backfill failed for %s: %s", sym, e)
        try:
            with _lock:
                _attempts[(sym, str(trade_date))] = time.time() + _COOLDOWN_MISS_SEC
        except Exception:  # noqa: BLE001
            pass
        return {"status": "error", "added": 0}


def ensure_many(
    symbols: list[str],
    trade_date: date | None = None,
    *,
    kind: str = "real",
) -> None:
    """批量补全 (最多 4 并发), 供批量分时接口使用; 单只失败不影响其他。"""
    syms = [s.strip().upper() for s in symbols if s and "." in str(s)]
    if not syms or kind != "real":
        return
    if len(syms) == 1:
        ensure_intraday_history(syms[0], trade_date, kind=kind)
        return
    with ThreadPoolExecutor(max_workers=min(4, len(syms))) as pool:
        list(pool.map(lambda s: ensure_intraday_history(s, trade_date, kind=kind), syms))
