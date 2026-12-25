"""单票做 T 配对回放。只读 RealtimeStore，不触发补数、推送或写回。"""

from datetime import date
from math import ceil, isfinite
from statistics import pstdev
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.markets import current_trade_date, market_limit_pct, market_of
from app.services.free_realtime import intraday_vwap as vw


class Replay(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    gated: bool = True
    mode: Literal["managed", "fixed", "legacy"] = "managed"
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
            pl.col("last_price").max().alias("h"),
            pl.col("last_price").min().alias("l"),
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


def session_end(symbol, ts):
    return sum(b - a for a, b in vw.sessions(symbol, vw.local(symbol, ts).date()))


def net_at(symbol, cfg, entry, buy, price):
    gross = (price - entry) * cfg.qty * (1 if buy else -1)
    fees = fee(symbol, cfg, entry * cfg.qty, not buy) + fee(symbol, cfg, price * cfg.qty, buy)
    return gross - fees, fees


def exit_check(symbol, cfg, pos, window):
    """只用完成分钟，收益率单位为百分点。成交由调用者单独确认。"""
    p = window[-1]
    profile = vw.PROFILES[market_of(symbol)]
    sign = 1 if pos["side"] == "buy" else -1
    estimate = p.price * (1 - sign * cfg.slippage / 10000)
    net, _ = net_at(symbol, cfg, pos["price"], sign == 1, estimate)
    pct = net * 100 / (pos["price"] * cfg.qty)
    pos["peak"] = max(pos["peak"], pct)
    pos["trough"] = min(pos["trough"], pct)
    if sign * (p.price - pos["price"]) <= -profile.stop * pos["atr"]:
        return "风险止损"
    if p.index + 1 >= session_end(symbol, p.ts) - 5:
        return "尾盘退出"
    if pos["peak"] >= profile.trail and pct <= pos["peak"] * 0.65:
        return "移动止盈"
    if p.index + 1 - pos["start"] >= profile.timeout:
        return "时间退出"
    if (
        pos["kind"] == "vwap_z"
        and pct >= profile.minimum
        and len(window) >= 21
        and p.index - window[-21].index == 20
    ):
        sigma = pstdev(q.price - q.vwap for q in window[-21:-1])
        if sign * (p.price - p.vwap) >= -profile.target * sigma:
            return "均值止盈"
    return None


def simulate(symbol, cfg, bars, allow=None):
    """allow 可注入独立闸门，已持仓时主动退出不受提醒预算限制。"""
    market = market_of(symbol)
    t1 = market == "cn" and cfg.asset in ("stock", "etf")
    available = cfg.inventory
    trades = []
    blocked = signals = 0
    pos = None
    history = []
    fixed = cfg.mode == "fixed" or (
        "hold" in cfg.model_fields_set and "mode" not in cfg.model_fields_set
    )
    legacy = cfg.mode == "legacy"
    end = session_end(symbol, next(iter(bars.values()))["ts_ms"]) if bars else 0
    for p in vw.points(symbol, bars.values()):
        history.append(p)
        idx = p.index + 1
        if pos and (p.index != pos["last"] + 1 or not bars.get(idx)):
            break
        d = vw.decide(history, market, legacy=legacy)
        if d and cfg.strategy not in ("both", d.kind):
            d = None
        if d:
            signals += 1
            if allow and idx in bars and (legacy or not pos) and not allow(d, idx):
                blocked += 1
                d = None
        if pos:
            pos["last"] = p.index
            reason = exit_check(symbol, cfg, pos, history)
            if fixed:
                reason = "定时退出" if idx >= pos["start"] + cfg.hold else None
            elif legacy:
                reason = "反向信号" if d and d.side != pos["side"] else None
            if not reason:
                blocked += int(bool(d))
                continue
            buy = pos["side"] == "buy"
            price = fill(symbol, cfg, bars, idx, not buy)
            if price is None:
                break
            net, fees = net_at(symbol, cfg, pos["price"], buy, price)
            trades.append(
                dict(
                    kind=pos["kind"],
                    side=pos["side"],
                    signal=pos["signal"],
                    entry_time=pos["time"],
                    exit_time=vw.local(symbol, bars[idx]["first_ts"]).strftime("%H:%M:%S"),
                    entry=pos["price"],
                    exit=price,
                    reason=reason,
                    fees=fees,
                    net=net,
                    pct=net / (pos["price"] * cfg.qty) * 100,
                    mfe=pos["peak"],
                    mae=pos["trough"],
                    minutes=idx - pos["start"],
                )
            )
            pos = None
            continue
        if not d:
            continue
        buy = d.side == "buy"
        if (
            idx >= end
            or (fixed and idx + cfg.hold >= end)
            or (not fixed and not legacy and idx >= end - 10)
            or ((t1 or not buy) and available < cfg.qty)
        ):
            blocked += 1
            continue
        entry = fill(symbol, cfg, bars, idx, buy)
        if entry is None:
            blocked += 1
            continue
        if t1:
            available -= cfg.qty
        pos = dict(
            kind=d.kind,
            side=d.side,
            price=entry,
            start=idx,
            last=p.index,
            time=vw.local(symbol, bars[idx]["first_ts"]).strftime("%H:%M:%S"),
            signal=vw.local(symbol, p.ts).strftime("%H:%M"),
            peak=0.0,
            trough=0.0,
            atr=vw.atr(history),
        )
    if pos:
        close = bars.get(end - 1)
        pos["mark"] = (
            net_at(symbol, cfg, pos["price"], pos["side"] == "buy", close["c"])[0]
            if close
            else None
        )
    return dict(bars=len(bars), signals=signals, blocked=blocked, unresolved=pos, trades=trades)


def summary(rows):
    trades = [trade for row in rows for trade in row["trades"]]
    pending = [row["unresolved"] for row in rows if row["unresolved"]]
    opened = len(trades) + len(pending)
    pnl = peak = drawdown = 0.0
    for trade in trades:
        pnl += trade["net"]
        peak = max(peak, pnl)
        drawdown = max(drawdown, peak - pnl)
    wins = [t["net"] for t in trades if t["net"] > 0]
    losses = [-t["net"] for t in trades if t["net"] < 0]
    return dict(
        payoff=(sum(wins) / len(wins)) / (sum(losses) / len(losses)) if wins and losses else None,
        opened=opened,
        count=len(trades),
        closure=len(trades) / opened if opened else None,
        net=pnl,
        fees=sum(t["fees"] for t in trades),
        wins=len(wins),
        drawdown=drawdown,
        expected=pnl / len(trades) if trades else None,
        marked=pnl + sum(p["mark"] for p in pending)
        if all(p["mark"] is not None for p in pending)
        else None,
    )


def validate_order(symbol, cfg):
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


def replay(store, symbol, cfg, gate_factory=None):
    validate_order(symbol, cfg)
    market = market_of(symbol)
    today = current_trade_date(symbol)
    days = store.available_days(symbol, kind="real", limit=min(cfg.end or today, today))[
        -cfg.days :
    ]
    rows = []
    baseline = []
    for day in days:
        df = store.list_day(symbol, day, kind="real")
        if not df.is_empty() and "index" in df["asset_type"].to_list():
            raise ValueError("指数不可直接成交")
        bars = minutes(symbol, df, day)

        def gate(bars=bars):
            return gate_factory(symbol, bars) if cfg.gated and gate_factory else None

        result = simulate(symbol, cfg, bars, gate())
        rows.append({"date": str(day), **result})
        baseline.append(simulate(symbol, cfg.model_copy(update={"mode": "legacy"}), bars, gate()))
    return dict(
        symbol=symbol,
        currency={"cn": "CNY", "hk": "HKD", "us": "USD"}[market],
        days=rows,
        baseline=summary(baseline),
        **summary(rows),
    )
