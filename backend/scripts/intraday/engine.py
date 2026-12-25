"""Sparse historical playback for the CN stock/ETF subset of the current P0 model."""

from collections import Counter, defaultdict
from datetime import datetime, time
from heapq import heappop, heappush

import numpy as np

from app.markets import CN_TZ
from app.services.free_realtime import intraday_vwap as vw
from app.services.free_realtime.vwap_replay import exit_check, fill, net_at
from app.services.free_realtime.vwap_risk import Ledger, Replay, plan

from .experiments import EXPERIMENTS, adaptive_exit, reject, risk_atr
from .history import CLOCK, candidates, indicators, load, universe

MODES = ("vwap_z", "vwap_pullback", "both")
STARTS = (CLOCK - 1).tolist()


class Instrument:
    def __init__(self, root, symbol):
        self.symbol = symbol
        self.sector, self.name, self.group = universe()[symbol]
        self.etf = self.sector == "ETF"
        days, fields, valid, self.quality = load(root, symbol)
        self.days = days.tolist()
        self.fields = fields
        self.length, self.avg, self.tr, flags = indicators(fields, valid)
        self.events = defaultdict(list)
        self.begin = np.argmax(self.avg > 0, axis=1)
        for i, j in zip(*candidates(fields[3], fields[4], self.avg, self.tr, flags), strict=True):
            self.events[int(i)].append(int(j))


class Day:
    def __init__(self, inst, i):
        self.sym = inst.symbol
        self.date = inst.days[i]
        self.limit = int(inst.length[i])
        self.zero = int(datetime.combine(self.date, time(), CN_TZ).timestamp() * 1000)
        self.name = inst.name
        self.o, self.h, self.l, self.c, self.v = (f[i].tolist() for f in inst.fields[:5])
        self.avg, self.tr = inst.avg[i].tolist(), inst.tr[i].tolist()
        self.begin = int(inst.begin[i])
        self.prev = float(inst.fields[3][i - 1, -1]) if i else 0
        self.inventory = 0
        if i and np.isfinite(self.prev) and self.prev > 0:
            self.inventory = int((80000 if inst.etf else 56000) / self.prev / 100) * 100
        self.min_qty = 200 if self.sym.startswith("688") else 100
        self.cfg = Replay(
            mode="managed",
            trade_mode="base",
            asset="etf" if inst.etf else "stock",
            qty=100,
            inventory=self.inventory,
            etf_limit=20
            if self.sym == "588000.SH"
            or (self.sym == "159915.SZ" and self.date.isoformat() >= "2020-08-24")
            else 10,
        )
        self.cache = {}
        self.trades = {}
        self.signals = []
        if self.inventory >= self.min_qty:
            for j in inst.events.get(i, ()):
                window = [self.point(k) for k in range(max(self.begin, j - 23), j + 1)]
                d = vw.decide(window)
                if d:
                    self.signals.append((j + 1, d, vw.atr(window)))

    def point(self, k):
        if k not in self.cache:
            self.cache[k] = vw.Point(
                self.zero + STARTS[k] * 60000, self.c[k], self.v[k], self.avg[k], k, self.tr[k]
            )
        return self.cache[k]

    def price(self, i, buy, qty):
        if i >= self.limit or self.v[i] < qty:
            return None
        # Aggregate volume is an execution feasibility check only. Never used to size an order.
        bars = {
            i - 1: {"volume": 0},
            i: dict(
                first_volume=self.v[i],
                o=self.o[i],
                prev_close=self.prev,
                first_ts=self.zero + STARTS[i] * 60000,
                name=self.name,
            ),
        }
        px = fill(self.sym, self.cfg, bars, i, buy)
        if px and self.sym.startswith("30") and self.date.isoformat() < "2020-08-24":
            edge = int(self.prev * (110 if buy else 90) + 0.50000001) / 100
            if (buy and px >= edge) or (not buy and px <= edge):
                return None
        return px

    def trade(self, start, d, atr, proposal, *, adaptive=False):
        qty = proposal.qty
        buy = d.side == "buy"
        entry = self.price(start, buy, qty)
        if entry is None:
            return None
        cfg = self.cfg.model_copy(update={"qty": qty})
        pos = dict(
            kind=d.kind, side=d.side, start=start, atr=atr, price=entry, peak=0.0, trough=0.0
        )
        history = [self.point(k) for k in range(start - 20, start)]
        stop = self.limit
        reason = "行情中断"
        for k in range(start, self.limit):
            history.append(self.point(k))
            if adaptive:
                point = history[-1]
                estimate = point.price * (1 + (-1 if buy else 1) * cfg.slippage / 10000)
                net, _ = net_at(self.sym, cfg, entry, buy, estimate)
                pct = net * 100 / (entry * qty)
                pos["peak"] = max(pos["peak"], pct)
                pos["trough"] = min(pos["trough"], pct)
                trigger = adaptive_exit(pos, point, net)
            else:
                trigger = exit_check(self.sym, cfg, pos, history)
            if trigger:
                stop = k + 1
                reason = trigger
                break
        price = self.price(stop, not buy, qty)
        closed = price is not None
        last = price if closed else self.c[-1]
        net, fees = (
            net_at(self.sym, cfg, entry, buy, last)
            if np.isfinite(last) and last > 0
            else (None, None)
        )
        return dict(
            symbol=self.sym,
            date=self.date,
            kind=d.kind,
            side=d.side,
            start=start,
            stop=stop,
            qty=qty,
            entry=entry,
            exit=price,
            fees=fees,
            net=net,
            closed=closed,
            reason=reason,
            peak=pos["peak"],
            trough=pos["trough"],
            cash=proposal.cash,
            loss=proposal.loss,
        )


class Gate:
    """Supply the same last 19 completed bars and current open as the realtime gate."""

    def __init__(self, day):
        from app.custom import easyquotation_t_signal as t

        self.t = t
        self.day = day
        self.runtime = t._TSignalRuntime(self)

    def list_today(self, sym):
        i = self.index
        b = self.day
        return [dict(h=b.h[k], l=b.l[k], c=b.c[k]) for k in range(i - 19, i)] + [
            dict(h=b.o[i], l=b.o[i], c=b.o[i])
        ]

    def accept(self, i, d):
        t = self.t
        self.index = i
        b = self.day
        ts = b.zero + STARTS[i] * 60000
        self.runtime.gate.sweep(set())
        signal = t.TSignal(
            symbol=b.sym,
            kind=d.kind,
            side=d.side,
            name=b.name,
            ts_ms=ts,
            price=b.o[i],
            prev_close=b.prev,
            change_pct=(b.o[i] / b.prev - 1) * 100,
            score=75 + 5 * len(d.evidence),
            detail="",
            severity="medium",
        )
        return bool(t.POLLER._score_and_gate([signal], t.DEFAULT_CONFIG, ts, preview=self.runtime))


def run_day(days, mode, scope):
    """Precompute exits privately. Do not release cash or recognize P&L until their event."""
    adaptive = mode in ("exit", "combined")
    state = Ledger()
    remaining = {s: b.inventory for s, b in days.items()}
    gates = {}
    busy = set()
    last_exit = {}
    rejected = Counter()
    trades = []
    events = []
    for sym, b in days.items():
        for i, d, atr in b.signals:
            if mode in EXPERIMENTS or mode == d.kind:
                heappush(events, (i, sym, 1, d, atr))
    while events:
        i, sym, opening, d, atr = heappop(events)
        b = days[sym]
        cfg = b.cfg
        if not opening:
            state.cash -= d["cash"]
            state.reserved -= d["loss"]
            state.settle(d["net"], cfg.risk)
            busy.remove(sym)
            last_exit[sym] = i
            continue
        if sym in busy or last_exit.get(sym) == i or i >= b.limit:
            continue
        reason = reject(b, i, d, atr, mode, sym in last_exit)
        if reason:
            rejected[reason] += 1
            continue
        cap = min(remaining[sym], int(b.v[i - 1] * 0.05))
        if cap < b.min_qty:
            rejected["lot"] += 1
            continue
        proposal = plan(
            sym,
            cfg,
            cfg.risk,
            state,
            b.o[i],
            risk_atr(atr) if adaptive else atr,
            d.side,
            "base",
            limit=cap,
        )
        if proposal.qty < b.min_qty:
            rejected[proposal.reason or "lot"] += 1
            continue
        if sym not in gates:
            gates[sym] = Gate(b)
        if not gates[sym].accept(i, d):
            rejected["gate"] += 1
            continue
        # The exit window can be shared because all CN stock/ETF fees here are proportional.
        key = (i, proposal.qty, adaptive)
        if key not in b.trades:
            b.trades[key] = (
                b.trade(i, d, atr, proposal, adaptive=True)
                if adaptive
                else b.trade(i, d, atr, proposal)
            )
        trade = b.trades[key]
        if not trade:
            rejected["fill"] += 1
            continue
        trades.append(dict(**trade, scope=scope, mode=mode))
        remaining[sym] -= proposal.qty
        busy.add(sym)
        state.cash += proposal.cash
        state.reserved += proposal.loss
        if trade["closed"]:
            heappush(events, (trade["stop"], sym, 0, trade, None))
    return trades, rejected
