"""Counterfactual T+0 event study on 159915 only. Minutes are end-labelled."""

import argparse
from pathlib import Path

import numpy as np
import polars as pl

from app.services.free_realtime.vwap_risk import Replay, fee

from .history import load

SYMBOL = "159915.SZ"
CASH = 200000
RATE = fee(SYMBOL, Replay(asset="etf", qty=100, inventory=100, all_in=True), 1.0, False)
BANDS = (30, 50, 80, 100, 150, 200)
LEVELS = (30, 50, 80, 100)
EXITS = (*LEVELS, "VWAP", "上轨")
LAST = 235  # 14:55 open
END = 236  # last retry 14:56

NONE = "不过滤"
MIX = "组合过滤"


def lag(a, n):
    x = np.roll(a, n, axis=1)
    x[:, :n] = np.nan
    return x


def vwap(volume, amount):
    total = volume.cumsum(axis=1)
    return np.divide(
        amount.cumsum(axis=1), total, out=np.full_like(total, np.nan, dtype=float), where=total > 0
    )


def risks(c, low_prices, v, avg, market, market_avg):
    low = np.minimum.accumulate(low_prices, axis=1)
    fresh = (low_prices < lag(low, 1)).astype(float)
    lows = np.cumsum(fresh, axis=1)
    vol = v.cumsum(axis=1)

    def lift(prices):
        return np.max(prices / np.minimum.accumulate(prices, axis=2) - 1, axis=2)

    bounce = np.full_like(c, np.nan)
    bounce[:, 4:] = lift(np.lib.stride_tricks.sliding_window_view(c, 5, axis=1))
    prev = np.r_[np.nan, low_prices[:-1].min(axis=1)]
    daily = pl.Series(c[:, -1]).rolling_mean(20).shift(1).to_numpy()
    down = (c / lag(c, 5) < 0.997) & ((vol - lag(vol, 5)) > 0.75 * (lag(vol, 5) - lag(vol, 15)))
    filters = {
        "均线下倾": avg / lag(avg, 10) < 0.999,
        "放量下跌": down,
        "连续新低": lows - lag(lows, 10) >= 3,
        "反弹衰减": (bounce < lag(bounce, 5)) & (lag(bounce, 5) < lag(bounce, 10)),
        "大盘走弱": market < market_avg * 0.995,
        "跌破昨低": c < prev[:, None],
        "日线偏弱": np.broadcast_to((np.r_[np.nan, c[:-1, -1]] < daily)[:, None], c.shape),
    }
    filters[MIX] = np.sum(list(filters.values()), axis=0) >= 2
    filters["组合当日暂停"] = np.maximum.accumulate(filters[MIX][:, 14:], axis=1)
    filters["组合当日暂停"] = np.pad(filters["组合当日暂停"], ((0, 0), (14, 0)))
    return filters


class Market:
    def __init__(self, root):
        days, fields, valid, _ = load(root, SYMBOL)
        other, bars, good, _ = load(root, "510300.SH")
        if not np.array_equal(days, other) or not valid.all() or not good.all():
            raise ValueError("分钟数据未对齐")
        self.days = days
        self.n = len(days)
        self.o, self.h, self.l, self.c, self.v, amount = fields
        self.avg = vwap(self.v, amount)
        self.market = bars[3]
        self.filters = risks(self.c, self.l, self.v, self.avg, bars[3], vwap(bars[4], bars[5]))
        self.dev = 10000 * (self.c / self.avg - 1)

        self.years = days.astype("datetime64[Y]").astype(int) + 1970
        self.monday = days - (days.astype(int) + 3) % 7
        self.week, self.week_id = np.unique(self.monday, return_inverse=True)
        self.week_days = np.bincount(self.week_id)
        self.down = (self.c[:, -1] <= self.o[:, 0] * 0.985) & (
            (self.dev[:, 14:] < 0).mean(axis=1) >= 0.75
        )
        prev = np.r_[np.nan, self.c[:-1, -1]]
        limit = np.where(days >= np.datetime64("2020-08-24"), 0.2, 0.1)
        self.upper = np.floor(prev * (1 + limit) * 1000 + 0.50000001) / 1000
        self.lower = np.floor(prev * (1 - limit) * 1000 + 0.50000001) / 1000


def signals(m, band, confirm):
    """One first touch per excursion, rearm after recovery by 10 bp."""
    armed = np.ones(m.n, bool)
    pending = np.full(m.n, -10)
    out = np.zeros_like(m.c, bool)
    for t in range(14, 210):
        seen = m.v[:, t] > 0
        armed |= seen & (m.dev[:, t] > -band + 10)
        touch = armed & seen & (m.dev[:, t] <= -band)
        armed[touch] = False
        pending[touch] = t
        if not confirm:
            out[:, t] = touch
        else:
            hit = (
                (t - pending >= 2)
                & (t - pending <= 5)
                & seen
                & (m.dev[:, t] < 0)
                & (m.c[:, t] > m.c[:, t - 1])
                & (m.c[:, t - 1] > m.c[:, t - 2])
            )
            out[:, t] = hit
            pending[hit] = -10
    return np.nonzero(out)


def first(mask):
    return np.where(mask.any(axis=1), mask.argmax(axis=1), LAST)


class Events:
    def __init__(self, m, band, confirm, *, entries=None):
        self.d, t = signals(m, band, confirm) if entries is None else entries
        self.t = t
        d = self.d
        self.i = i = t + 1
        self.p = p = m.o[d, i]
        self.reject = {k: a[d, t] for k, a in m.filters.items()}
        self.band = band
        self.entry = "企稳" if confirm else "触轨"
        self.ordinal = np.arange(len(d)) - np.searchsorted(d, d) + 1
        clock = np.arange(240)[None, :]
        active = (clock >= i[:, None]) & (clock < LAST) & (m.v[d] > 0)
        high = np.where(active, m.h[d], 0).max(axis=1)
        low = np.where(active, m.l[d], np.inf).min(axis=1)
        self.up = 10000 * (high / p - 1)
        self.mae = 10000 * (low / p - 1)
        self.hit = {}
        self.stop = {}
        close = m.c[d]
        for x in LEVELS:
            self.hit[x] = first(active & (close >= p[:, None] * (1 + x / 10000) - 1e-10))
            self.stop[x] = first(active & (close <= p[:, None] * (1 - x / 10000) + 1e-10))
        self.hit["VWAP"] = first(active & (m.dev[d] >= 0))
        self.hit["上轨"] = first(active & (m.dev[d] >= band))
        self.liquid = (m.v[d, i] > 0) & (p < m.upper[d])
        self.after = active.any(axis=1)
        self.m = m

    def costs(self, slip):
        m = self.m
        d = self.d
        self.buy = self.p * (1 + slip / 10000)
        self.qty = np.floor(CASH / (self.buy * (1 + RATE)) / 100) * 100
        self.ok = (self.buy < m.upper[d]) & (m.v[d, self.i] >= self.qty)
        self.sell = m.o[d] * (1 - slip / 10000)
        available = (m.v[d] >= self.qty[:, None]) & (self.sell > m.lower[d, None])
        slots = np.arange(240)[None, :]
        next_slot = np.where(available & (slots <= END), slots, 240).astype(np.int16)
        self.next = np.minimum.accumulate(next_slot[:, ::-1], axis=1)[:, ::-1]

    def play(self, target, stop):
        hit = self.hit[target]
        loss = self.stop[stop]
        order = np.minimum(np.minimum(hit, loss) + 1, LAST)
        exit_idx = self.next[np.arange(len(order)), order]
        closed = exit_idx < 240
        sell = np.where(
            closed, self.sell[np.arange(len(order)), exit_idx.clip(max=239)], self.m.c[self.d, -1]
        )
        unit = sell * (1 - RATE) - self.buy * (1 + RATE)
        reason = np.select(
            [~closed, order == LAST, loss <= hit], ["未平估值", "尾盘", "止损"], default="止盈"
        )
        return exit_idx, unit, reason

    def choose(self, mask):
        rows = np.flatnonzero(mask)
        return rows[np.r_[True, np.diff(self.d[rows]) != 0]] if len(rows) else rows

    def book(self, outcome, filter_name):
        idx, unit, _ = outcome
        ok = self.ok if filter_name == NONE else self.ok & ~self.reject[filter_name]
        a = self.choose(ok)
        end = np.full(self.m.n, 240)
        end[self.d[a]] = idx[a]
        b = self.choose(ok & (self.t > end[self.d]))
        cash = np.full(self.m.n, float(CASH))
        for rows in (a, b):
            days = self.d[rows]
            qty = np.minimum(
                self.qty[rows], np.floor(cash[days] / (self.buy[rows] * (1 + RATE)) / 100) * 100
            )
            pnl = unit[rows] * qty
            cash[days] += pnl
            yield rows, qty, pnl, cash.copy() - CASH


def streak(loss):
    return int(np.diff(np.flatnonzero(np.r_[True, ~loss, True])).max() - 1)


def metrics(m, day, active):
    win = day > 1e-6
    count = np.bincount(m.week_id, weights=win)
    full = count[m.week_days == 5]
    weekly = np.bincount(m.week_id, weights=day)
    return dict(
        days=active.sum(),
        wins=win.sum(),
        losses=(day < 0).sum(),
        net=day.sum(),
        net50=(day >= 1000).sum(),
        net100=(day >= 2000).sum(),
        worst=day.min(),
        date=str(m.days[day.argmin()]),
        streak=streak(day < 0),
        active_streak=streak(day[active] < 0),
        down=(active & m.down).sum(),
        down_net=day[m.down].sum(),
        recent=day[m.years >= 2022].sum(),
        week_win=(weekly > 0).sum(),
        avg=count.mean(),
        full_avg=full.mean(),
        **{f"w{i}": (count >= i).sum() for i in (3, 4, 5)},
        **{f"f{i}": (full >= i).sum() for i in (3, 4, 5)},
    )


def describe(e, group, mask):
    m = e.m
    rows = mask & e.liquid & e.after
    days = np.unique(e.d[rows])
    data = dict(band=e.band, entry=e.entry, group=group, events=rows.sum(), days=len(days))
    if rows.any():
        data.update(
            mae50=np.median(e.mae[rows]),
            mae05=np.percentile(e.mae[rows], 5),
            worst=e.mae[rows].min(),
        )
    for level in EXITS:
        hit = rows & ((e.up >= level - 1e-8) if isinstance(level, int) else (e.hit[level] < LAST))
        data[f"h{level}"] = hit.sum()
        data[f"d{level}"] = len(np.unique(e.d[hit]))
        if group == "全部":
            end = np.full(m.n, -1)
            rounds = 0
            for r in np.flatnonzero(rows):
                d = e.d[r]
                if e.t[r] <= end[d]:
                    continue
                end[d] = e.hit[level][r]
                rounds += int(end[d] < LAST)
            data[f"rounds{level}"] = rounds
    return data


def account(e, name, goal=False, stop=50):
    """Single daily entry, available cash capped at 200k. Halt on unresolved exit."""
    m = e.m
    cash = float(CASH)
    records = []
    last = -1
    for j, d in enumerate(e.d):
        if d == last or (name != NONE and e.reject[name][j]):
            continue
        cost = e.buy[j] * (1 + RATE)
        qty = int(min(CASH, cash) / cost / 100) * 100
        if not qty or m.v[d, e.i[j]] < qty or e.buy[j] >= m.upper[d]:
            continue
        last = d
        hit = e.hit[50][j]
        if goal:
            enough = (m.c[d] * (1 - 2 / 10000) * (1 - RATE) - cost) * qty >= 1000
            slots = np.flatnonzero(enough & (m.v[d] > 0) & (np.arange(240) >= e.i[j]))
            hit = slots[0] if slots.size else LAST
        k = min(hit + 1, e.stop[stop][j] + 1, LAST)
        while k <= END and (m.v[d, k] < qty or e.sell[j, k] <= m.lower[d]):
            k += 1
        closed = k <= END
        price = e.sell[j, k] if closed else m.c[d, -1]
        net = (price * (1 - RATE) - cost) * qty
        cash += net
        records.append(
            dict(
                band=e.band,
                sl=stop,
                entry=e.entry,
                rule=name,
                goal=goal,
                date=str(m.days[d]),
                shares=qty,
                closed=bool(closed),
                net=net,
                equity=cash,
            )
        )
        if not closed:
            break
    return records


def run(m, output):
    output.mkdir(exist_ok=True, parents=True)
    accounts = []
    sensitivity = []
    grid, events, daily, weeks, annual, trades = [], [], [], [], [], []
    floor = np.minimum.accumulate(np.where(m.v[:, 14:234] > 0, m.l[:, 14:234], np.inf), axis=1)
    ideal = np.where(m.v[:, 15:235] > 0, m.h[:, 15:235], 0) / floor
    print(
        "理想低高价差天数",
        [(x, int((ideal.max(axis=1) >= 1 + x / 10000 - 1e-10).sum())) for x in LEVELS],
    )
    for band in BANDS:
        for confirm in (False, True):
            e = Events(m, band, confirm)
            for label, mask in [
                ("全部", True),
                ("首次", e.ordinal == 1),
                ("第二次", e.ordinal == 2),
                ("第三次起", e.ordinal >= 3),
                ("上午", e.i < 120),
                ("下午", e.i >= 120),
            ]:
                events.append(describe(e, label, mask))
            if band == 50:
                for slip in (0, 1, 2, 4):
                    e.costs(slip)
                    for rule in (NONE, "组合当日暂停"):
                        idx, unit, why = e.play(50, 50)
                        rows, _, net, day = next(e.book((idx, unit, why), rule))
                        sensitivity.append(
                            dict(
                                entry=e.entry,
                                rule=rule,
                                slip=slip,
                                days=len(rows),
                                wins=(net > 0).sum(),
                                net=net.sum(),
                                net50=(net >= 1000).sum(),
                                down_losses=(day[m.down] < 0).sum(),
                                marked=net[idx[rows] == 240].sum(),
                            )
                        )
            for slip in (1, 2, 4):
                e.costs(slip)
                if band == 50 and slip == 2:
                    for name in (NONE, MIX, "组合当日暂停", "日线偏弱"):
                        accounts.extend(account(e, name))
                    accounts.extend(account(e, NONE, True))
                if band == 150 and not confirm and slip == 2:
                    for name in (NONE, MIX, "组合当日暂停"):
                        accounts.extend(account(e, name, stop=80))
                for target in EXITS:
                    for stop in LEVELS:
                        base = band == target == stop == 50 and slip == 2
                        outcome = e.play(target, stop)
                        idx, unit, reason = outcome
                        for name in [NONE, *e.reject] if base else [NONE]:
                            parts = []
                            for cap, (rows, _qty, _pnl, day) in enumerate(e.book(outcome, name), 1):
                                parts.append(rows)
                                r = np.concatenate(parts)
                                active = np.zeros(m.n, bool)
                                active[e.d[r]] = True
                                key = dict(
                                    band=band,
                                    entry=e.entry,
                                    tp=str(target),
                                    sl=stop,
                                    cap=cap,
                                    slip=slip,
                                    rule=name,
                                )
                                grid.append(
                                    dict(
                                        **key,
                                        orders=len(r),
                                        tp_count=(reason[r] == "止盈").sum(),
                                        sl_count=(reason[r] == "止损").sum(),
                                        open=(idx[r] == 240).sum(),
                                        **metrics(m, day, active),
                                    )
                                )
                                if not base or cap != 1:
                                    continue
                                for y in np.unique(m.years):
                                    a = m.years == y
                                    annual.append(
                                        dict(
                                            **key,
                                            year=y,
                                            days=active[a].sum(),
                                            wins=(day[a] > 0).sum(),
                                            net=day[a].sum(),
                                            net50=(day[a] >= 1000).sum(),
                                        )
                                    )
                                for j in rows:
                                    trades.append(
                                        dict(
                                            **key,
                                            date=str(m.days[e.d[j]]),
                                            buy_slot=e.i[j],
                                            sell_slot=idx[j],
                                            buy=e.buy[j],
                                            shares=e.qty[j],
                                            reason=reason[j],
                                            net=unit[j] * e.qty[j],
                                        )
                                    )
                                for d in range(m.n):
                                    daily.append(
                                        dict(
                                            **key,
                                            date=str(m.days[d]),
                                            active=bool(active[d]),
                                            down=bool(m.down[d]),
                                            net=day[d],
                                        )
                                    )
                                for w, mon in enumerate(m.week):
                                    a = m.week_id == w
                                    weeks.append(
                                        dict(
                                            **key,
                                            monday=str(mon),
                                            sessions=a.sum(),
                                            wins=(day[a] > 0).sum(),
                                            net50=(day[a] >= 1000).sum(),
                                            net100=(day[a] >= 2000).sum(),
                                            net=day[a].sum(),
                                        )
                                    )
    summaries = []
    for group in pl.DataFrame(accounts).partition_by(["band", "sl", "entry", "rule", "goal"]):
        dates = group["date"].str.to_date().to_numpy()
        pos = np.searchsorted(m.days, dates)
        day = np.zeros(m.n)
        day[pos] = group["net"].to_numpy()
        active = np.zeros(m.n, bool)
        active[pos] = True
        equity = np.r_[CASH, group["equity"].to_numpy()]
        complete = bool(group["closed"].all())
        summaries.append(
            dict(
                band=group["band"][0],
                sl=group["sl"][0],
                entry=group["entry"][0],
                rule=group["rule"][0],
                goal=group["goal"][0],
                complete=complete,
                last=str(dates[-1]),
                equity=equity[-1],
                drawdown=(1 - equity / np.maximum.accumulate(equity)).max(),
                **(metrics(m, day, active) if complete else {}),
            )
        )
    for name, records in [
        ("summary", summaries),
        ("sensitivity", sensitivity),
        ("account", accounts),
        ("grid", grid),
        ("events", events),
        ("daily", daily),
        ("weeks", weeks),
        ("annual", annual),
        ("trades", trades),
    ]:
        pl.DataFrame(records, infer_schema_length=None).write_csv(
            output / f"{name}.csv", float_precision=6
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--out", type=Path, default=Path("data/user_data/reports/t0"))
    args = parser.parse_args()
    run(Market(args.root), args.out)
