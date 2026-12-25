"""单票做 T 配对回放。只读 RealtimeStore，不触发补数、推送或写回。"""

from collections import Counter
from heapq import heappop, heappush
from math import isfinite
from statistics import pstdev

import polars as pl

from app.markets import current_trade_date, market_limit_pct, market_of
from app.services.free_realtime import intraday_vwap as vw
from app.services.free_realtime.vwap_risk import Ledger, fee, plan, validate_order
from app.services.free_realtime.vwap_risk import Replay as Replay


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
    return portfolio({symbol: (cfg, bars, allow)})[symbol]


def portfolio(inputs):
    """按当日各市场首条快照的绝对时间推进，共用资金及熔断状态。"""
    ledger = Ledger()
    queue = []
    results = {}

    def advance(sym, stream):
        try:
            heappush(queue, (next(stream), sym, stream))
        except StopIteration as done:
            results[sym] = done.value

    for sym, (cfg, bars, allow) in inputs.items():
        advance(sym, _steps(sym, cfg, bars, allow, ledger))
    while queue:
        _, sym, stream = heappop(queue)
        advance(sym, stream)
    return results


def _steps(symbol, cfg, bars, allow, ledger):
    """allow 可注入独立闸门，已持仓时主动退出不受提醒预算限制。"""
    market = market_of(symbol)
    t1 = market == "cn" and cfg.asset in ("stock", "etf")
    original = cfg
    rejects = Counter()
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
        if idx in bars:
            yield bars[idx]["first_ts"]
        d = vw.decide(history, market, legacy=legacy)
        if d and cfg.strategy not in ("both", d.kind):
            d = None
        if d:
            signals += 1
            if cfg.trade_mode == "day" and not pos and d.side == "sell":
                rejects["空仓仅先买"] += 1
                blocked += 1
                continue
            if cfg.trade_mode and not pos and idx in bars and (legacy or fixed or idx < end - 10):
                proposal = plan(
                    symbol,
                    cfg,
                    cfg.risk,
                    ledger,
                    bars[idx]["o"],
                    vw.atr(history),
                    d.side,
                    cfg.trade_mode,
                    ts=bars[idx]["first_ts"],
                    ref=bars[idx].get("ref"),
                    limit=available if t1 else 10_000_000,
                )
                if not proposal.qty:
                    blocked += 1
                    rejects[proposal.reason] += 1
                    continue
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
                    qty=cfg.qty,
                    stop=pos.get("stop"),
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
            if cfg.trade_mode:
                previous_halt = ledger.halted
                ledger.cash -= pos["cash"]
                ledger.reserved -= pos["loss"]
                ledger.settle(net * cfg.risk.fx(symbol), cfg.risk)
                if ledger.halted and not previous_halt:
                    trades[-1]["halt"] = ledger.halted
            cfg = original
            pos = None
            continue
        if not d:
            continue
        buy = d.side == "buy"
        if (
            idx >= end
            or (fixed and idx + cfg.hold >= end)
            or (not fixed and not legacy and idx >= end - 10)
            or ((t1 or not buy) and not cfg.trade_mode and available < cfg.qty)
        ):
            blocked += 1
            continue
        entry = fill(symbol, cfg, bars, idx, buy)
        if entry is None:
            blocked += 1
            continue
        sizing = {}
        if cfg.trade_mode:
            cfg = cfg.model_copy(update={"qty": proposal.qty})
            ledger.cash += proposal.cash
            ledger.reserved += proposal.loss
            sizing = dict(cash=proposal.cash, loss=proposal.loss, stop=proposal.stop)
        if t1:
            available -= cfg.qty
        pos = dict(
            **sizing,
            qty=cfg.qty,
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
    return dict(
        rejections=dict(rejects),
        bars=len(bars),
        signals=signals,
        blocked=blocked,
        unresolved=pos,
        trades=trades,
    )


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


def replay(store, symbol, cfg, gate_factory=None, refs=None):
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
        if refs and cfg.trade_mode:
            refs.history(symbol, day, bars)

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
