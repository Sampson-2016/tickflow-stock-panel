"""涨停监控 — 东方财富专题股池（盘中实时）服务。

数据源: quote.eastmoney.com/ztb 页面渲染用的同一组 push2ex 接口:
  涨停池 getTopicZTPool / 炸板池 getTopicZBPool / 跌停池 getTopicDTPool

设计要点:
  - 纯实时透传 + 进程内 TTL 缓存, 不落盘、不进 pipeline, 与 QuoteService
    的 parquet 写盘链路完全隔离, 避免竞态。
  - 分页参数名是 Pageindex (不是 page) — 写错时上游只返回 tc 总数、
    pool 明细为空, 是该接口的头号坑 (已实测踩过)。
  - 非交易日传当日 date, 上游自动回退最近交易日 (qdate 字段), 服务不
    自行推算交易日历。
  - 单池失败降级为空池 + degraded 标记; 三池全失败抛异常由 API 层转 502。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx

from app.market_time import cn_now, cn_today

logger = logging.getLogger(__name__)

_EM_BASE = "https://push2ex.eastmoney.com/getTopic{pool}Pool"
_EM_UT = "7eea3edcaed734bea9cbfc24409ed989"

# 池子标识 → 上游路径片段 (getTopic{X}Pool)
_POOLS: dict[str, str] = {"zt": "ZT", "zb": "ZB", "dt": "DT"}

# 一字板判定: 首次/最后封板时间均为 09:25:00 (集合竞价封死, 全天未开)
_YIZI_FBT = 92500

_TTL_TRADING = 5.0    # 盘中缓存秒数 (前端 10s 轮询, 多标签页共享)
_TTL_CLOSED = 30.0    # 休市缓存秒数 (数据不变, 放宽)
_TIMEOUT = 5.0


def is_trading_time() -> bool:
    """北京时间 交易日 9:25-15:05 之间 (含集合竞价与收盘缓冲)。"""
    now = cn_now()
    if now.weekday() >= 5:  # 周六/周日
        return False
    hm = now.hour * 60 + now.minute
    return 9 * 60 + 25 <= hm < 15 * 60 + 5


def _fmt_hhmmss(v: Any) -> str | None:
    """092500 → '09:25:00'。非法/缺失返回 None。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    if n <= 0 or n > 235959:
        return None
    s = f"{n:06d}"
    return f"{s[0:2]}:{s[2:4]}:{s[4:6]}"


def _fmt_price(v: Any) -> float | None:
    """上游价格单位为千分之一元 (akshare 同口径 /1000) → 元。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f / 1000.0 if f > 0 else None


def _norm_row(raw: dict, market: int | None) -> dict:
    """上游单行 → 前端友好字段 (口径见 docs/zt-pool-monitor.md)。"""
    symbol = str(raw.get("c") or "")
    if market is None:
        market = raw.get("m")
    suffix = ".SH" if market == 1 else ".SZ" if market == 0 else ""
    zttj = raw.get("zttj") or {}
    return {
        "symbol": f"{symbol}{suffix}" if symbol else "",
        "code": symbol,
        "name": str(raw.get("n") or ""),
        "price": _fmt_price(raw.get("p")),
        "change_pct": raw.get("zdp"),
        "amount": raw.get("amount"),
        "float_mv": raw.get("ltsz"),
        "total_mv": raw.get("tshare"),
        "turnover": raw.get("hs"),
        "seal_amount": raw.get("fund"),
        "first_seal_time": _fmt_hhmmss(raw.get("fbt")),
        "last_seal_time": _fmt_hhmmss(raw.get("lbt")),
        "reopen_count": raw.get("zbc"),
        "boards": raw.get("lbc"),
        "zt_days": zttj.get("days"),
        "zt_count": zttj.get("ct"),
        "industry": raw.get("hybk"),
    }


def _summary(zt: list[dict], zb: list[dict], dt: list[dict]) -> dict:
    zt_n = len(zt)
    zb_n = len(zb)
    total_seal = sum(r.get("seal_amount") or 0 for r in zt)
    boards = [r.get("boards") or 0 for r in zt]
    lianban = [r for r in zt if (r.get("boards") or 0) >= 2]
    yizi = [
        r for r in zt
        if r.get("first_seal_time") == "09:25:00" and r.get("last_seal_time") == "09:25:00"
    ]
    return {
        "zt_count": zt_n,
        "zb_count": zb_n,
        "dt_count": len(dt),
        "seal_rate": round(zt_n / (zt_n + zb_n), 4) if (zt_n + zb_n) > 0 else None,
        "total_seal_amount": total_seal,
        "max_boards": max(boards) if boards else 0,
        "lianban_count": len(lianban),
        "yizi_count": len(yizi),
    }


class ZtPoolService:
    """涨停池实时数据服务 — 模块级单例 `_default`。"""

    def __init__(self, timeout: float = _TIMEOUT, client: httpx.Client | None = None) -> None:
        self._timeout = timeout
        self._client = client if client is not None else httpx.Client(timeout=timeout)
        self._lock = threading.Lock()
        # 缓存: date → (payload, 缓存写入时刻, 上次成功 payload)
        self._cache: dict[str, tuple[dict, float, dict | None]] = {}

    # -- 对外入口 -------------------------------------------------------

    def fetch(self, date: str | None = None) -> dict:
        """拉取三池 + 概览。date=None → 北京当日 (上游自动回退最近交易日)。"""
        if not date:
            date = cn_today().strftime("%Y%m%d")
        date = date.replace("-", "")
        trading = is_trading_time()
        ttl = _TTL_TRADING if trading else _TTL_CLOSED

        with self._lock:
            hit = self._cache.get(date)
            if hit:
                payload, ts, _last_ok = hit
                if time.monotonic() - ts < ttl:
                    return payload

        pools: dict[str, list[dict]] = {}
        degraded = False
        as_of: str | None = None
        for key in _POOLS:
            raw, pool_as_of = self._fetch_pool(key, date)
            pools[key] = None if raw is None else [_norm_row(r, None) for r in raw]
            if pool_as_of:
                as_of = pool_as_of
            if raw is None:
                degraded = True

        failed = [k for k in _POOLS if pools.get(k) is None]
        if len(failed) == len(_POOLS):
            with self._lock:
                hit = self._cache.get(date)
                if hit:
                    payload, _ts, last_ok = hit
                    if last_ok is not None:
                        return last_ok
            raise RuntimeError("东财专题股池三池全部拉取失败")

        # 失败的池降级为空列表
        for k in _POOLS:
            if pools.get(k) is None:
                pools[k] = []

        payload = {
            "as_of": as_of or date,
            "fetched_at": cn_now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_trading_time": trading,
            "degraded": degraded,
            "failed_pools": failed,
            "summary": _summary(pools["zt"], pools["zb"], pools["dt"]),
            "pools": pools,
        }

        with self._lock:
            # 只缓存完全成功的结果作为 last_ok (降级结果也可短缓存, 避免风暴)
            prev = self._cache.get(date)
            last_ok = payload if not degraded else (prev[2] if prev else None)
            self._cache[date] = (payload, time.monotonic(), last_ok)
        return payload

    # -- 内部 ------------------------------------------------------------

    def _fetch_pool(self, key: str, date: str) -> tuple[list[dict] | None, str | None]:
        """拉单个池。失败返回 (None, None) 不抛。"""
        pool_seg = _POOLS[key]
        params = {
            "ut": _EM_UT,
            "dpt": "wz.ztzt",
            "Pageindex": "0",
            "pagesize": "10000",
            "sort": "fbt:asc",
            "date": date,
        }
        try:
            resp = self._client.get(_EM_BASE.format(pool=pool_seg), params=params)
            data = resp.json().get("data") or {}
            rows = data.get("pool") or []
            as_of = str(data.get("qdate") or "") or None
            return rows, as_of
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("zt_pool fetch %s failed: %s", key, e)
            return None, None


# 模块级单例 — API 层直接引用
_default = ZtPoolService()


def get_zt_pool_service() -> ZtPoolService:
    return _default
