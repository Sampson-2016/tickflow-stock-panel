"""单票做 T 配对回放。只读 RealtimeStore，不触发补数、推送或写回。"""

from datetime import date
from math import ceil, isfinite
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.markets import current_trade_date, market_limit_pct, market_of
from app.services.free_realtime import intraday_vwap as vw


class Replay(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    strategy: Literal["both", "vwap_z", "vwap_pullback"] = "both"
    asset: Literal["stock", "etf", "etf_t0", "bond"] = "stock"
    qty: int = Field(gt=0, le=10_000_000)
    inventory: int = Field(ge=0, le=100_000_000)
    hold: int = Field(default=15, ge=1, le=60)
    days: int = Field(default=5, ge=1, le=30)
    end: date | None = None
    slippage: float = Field(default=2, ge=0, le=100)
    lot: int = Field(default=100, ge=1, le=100000)
    all_in: bool = False
    etf_limit: Literal[10, 20] = 10


def fee(symbol, cfg, value, sell):
    """单边金额。佣金无最低额；按成本提示叠加规费，支持全佣口径。"""
    if symbol.endswith(".US"):
        return 1.0
    if symbol.endswith(".HK"):
        stamp = ceil(round(value * 0.001, 8)) if cfg.asset == "stock" else 0
        return value * 0.000177 + 0.5 + stamp
    if cfg.asset != "stock":
        return value * (
            (0.00005 if cfg.asset == "bond" else 0.000045) + (0 if cfg.all_in else 0.00004)
        )
    bj = symbol.endswith(".BJ")
    commission = 0.00005 if bj else 0.00008
    transfer = 0 if symbol.endswith(".SZ") else 0.00001
    regulatory = 0 if cfg.all_in else (0.000145 if bj else 0.0000541)
    return value * (commission + transfer + regulatory + (0.0005 if sell else 0))


def minutes(symbol, df, day):
    """标准快照聚合。补全行只有分钟收盘，不能当作下一分钟可成交报价。"""
    if df.is_empty():
        return {}
    df = df.filter(~pl.col("source").is_in(["backfill", "mock"]))
    if symbol.endswith(".HK"):
        df = df.filter(pl.col("source") != "tencent")
    df = (
        df.filter((pl.col("last_price") > 0) & pl.col("last_price").is_finite())
        .sort("ts_ms")
        .group_by((pl.col("ts_ms") // vw.MINUTE).alias("minute"), maintain_order=True)
        .agg(
            pl.col("ts_ms").last(),
            pl.col("last_price").last().alias("c"),
            pl.col("volume").last(),
            pl.col("last_price").first().alias("o"),
            pl.col("ts_ms").first().alias("first_ts"),
            pl.col("volume").first().alias("first_volume"),
            pl.col("prev_close").first(),
            pl.col("name").first(),
        )
    )
    result = {}
    for row in df.iter_rows(named=True):
        ts = row["ts_ms"]
        if not ts or vw.local(symbol, ts).date() != day:
            continue
        idx = vw.slot(symbol, ts)
        if idx is not None:
            result[idx] = row
    return result


def fill(symbol, cfg, bars, idx, buy):
    b = bars.get(idx)
    prior = bars.get(idx - 1)
    if not b or not prior:
        return None
    vol = b["first_volume"]
    if vol is None or prior["volume"] is None or not isfinite(vol) or vol <= prior["volume"]:
        return None
    price = b["o"] * (1 + (1 if buy else -1) * cfg.slippage / 10000)
    if market_of(symbol) == "cn":
        prev = b["prev_close"]
        if not prev or not isfinite(prev) or prev <= 0:
            return None
        limit = market_limit_pct(
            symbol, b["name"], trade_date=vw.local(symbol, b["first_ts"]).date()
        )
        if cfg.asset != "stock":
            limit = 20 if cfg.asset == "bond" else cfg.etf_limit
        # 向不利方向保守取整，封板不假设能排到成交。
        scale = 100 if cfg.asset == "stock" else 1000
        edge = int(prev * (1 + (1 if buy else -1) * limit / 100) * scale + 0.50000001) / scale
        if (buy and price >= edge) or (not buy and price <= edge):
            return None
    return price


def simulate(symbol, cfg, bars):
    t1 = market_of(symbol) == "cn" and cfg.asset in ("stock", "etf")
    available = cfg.inventory
    trades = []
    blocked = signals = 0
    unresolved = None
    free = 0
    end = sum(b - a for a, b in vw.sessions(symbol))
    history = []
    for point in vw.points(symbol, bars.values()):
        history.append(point)
        d = vw.decide(history)
        if not d or cfg.strategy not in ("both", d.kind):
            continue
        signals += 1
        start = point.index + 1
        stop = start + cfg.hold
        buy = d.side == "buy"
        if start < free or stop >= end or ((t1 or not buy) and available < cfg.qty):
            blocked += 1
            continue
        entry = fill(symbol, cfg, bars, start, buy)
        if entry is None:
            blocked += 1
            continue
        exit_price = fill(symbol, cfg, bars, stop, not buy)
        if exit_price is None or any(i not in bars for i in range(start, stop)):
            unresolved = {
                "time": vw.local(symbol, bars[start]["first_ts"]).strftime("%H:%M"),
                "side": d.side,
                "price": entry,
            }
            break
        if t1:
            available -= cfg.qty
        free = stop + 1
        gross = (exit_price - entry) * cfg.qty * (1 if buy else -1)
        fees = fee(symbol, cfg, entry * cfg.qty, not buy) + fee(
            symbol, cfg, exit_price * cfg.qty, buy
        )
        net = gross - fees
        trades.append(
            dict(
                kind=d.kind,
                side=d.side,
                signal=vw.local(symbol, point.ts).strftime("%H:%M"),
                entry_time=vw.local(symbol, bars[start]["first_ts"]).strftime("%H:%M:%S"),
                exit_time=vw.local(symbol, bars[stop]["first_ts"]).strftime("%H:%M:%S"),
                entry=entry,
                exit=exit_price,
                fees=fees,
                net=net,
                pct=net / (entry * cfg.qty) * 100,
            )
        )
    return dict(
        bars=len(bars), signals=signals, blocked=blocked, unresolved=unresolved, trades=trades
    )


def replay(store, symbol, cfg):
    market = market_of(symbol)
    if (market == "us" and cfg.asset != "stock") or (
        market == "hk" and cfg.asset not in ("stock", "etf")
    ):
        raise ValueError("资产类型与市场不匹配")
    lot = 1 if market == "us" else cfg.lot if market == "hk" else 10 if cfg.asset == "bond" else 100
    if cfg.qty % lot:
        raise ValueError(f"每笔数量必须是 {lot} 的整数倍")
    if market == "cn" and cfg.asset in ("stock", "etf") and cfg.inventory < cfg.qty:
        raise ValueError("T+1 品种需至少一笔可卖底仓")
    today = current_trade_date(symbol)
    days = store.available_days(symbol, kind="real", limit=min(cfg.end or today, today))[
        -cfg.days :
    ]
    rows = []
    for day in days:
        df = store.list_day(symbol, day, kind="real")
        if not df.is_empty() and "index" in df["asset_type"].to_list():
            raise ValueError("指数不可直接成交")
        result = simulate(symbol, cfg, minutes(symbol, df, day))
        rows.append({"date": str(day), **result})
    trades = [trade for row in rows for trade in row["trades"]]
    pnl = peak = drawdown = 0.0
    for trade in trades:
        pnl += trade["net"]
        peak = max(peak, pnl)
        drawdown = max(drawdown, peak - pnl)
    return dict(
        symbol=symbol,
        currency={"cn": "CNY", "hk": "HKD", "us": "USD"}[market],
        days=rows,
        count=len(trades),
        net=pnl,
        fees=sum(t["fees"] for t in trades),
        wins=sum(t["net"] > 0 for t in trades),
        drawdown=drawdown,
        expected=pnl / len(trades) if trades else None,
    )
