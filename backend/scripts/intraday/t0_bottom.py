"""Offline bottom confirmation after a 150 bp VWAP discount."""

import argparse
from pathlib import Path

import numpy as np
import polars as pl

from .t0 import CASH, NONE, Events, Market, account, lag, signals


def flags(m):
    c = m.c

    def past(x, start, end):
        return [lag(x, k) for k in range(start, end + 1)]

    old = lag(c, 3) / lag(c, 6) - 1
    now = c / lag(c, 3) - 1
    floor = np.minimum.reduce(past(m.l, 3, 10))
    return {
        "缩量": (old <= -0.005) & (sum(past(m.v, 1, 2)) + m.v <= 0.7 * sum(past(m.v, 3, 5))),
        "二探": (m.l >= floor)
        & (m.l <= floor * 1.002)
        & (np.minimum.reduce(past(m.l, 1, 2)) > m.l)
        & (np.maximum.reduce(past(c, 1, 2)) >= floor * 1.003)
        & (c > m.l),
        "减速": (c < lag(np.minimum.accumulate(c, axis=1), 1))
        & (old <= -0.003)
        & (now < 0)
        & (now >= old / 2),
        "突破": c > np.maximum.reduce(past(m.h, 1, 3)),
        "大盘企稳": (m.market >= lag(m.market, 3) * 1.001)
        & (m.market >= lag(m.market, 1))
        & (m.dev <= -100),
    }


def select(m, mask, quorum=None):
    d, t = signals(m, 150, False)
    pending = np.zeros_like(m.c, bool)
    pending[d, t] = True
    chosen = np.zeros_like(pending)
    last = np.full(len(m.c), -100)
    if quorum:
        seen = np.full((len(mask), m.n), -100)
    for i in range(14, 210):
        last[pending[:, i]] = i
        if quorum:
            for j, flag in enumerate(mask):
                seen[j, flag[:, i] & (m.v[:, i] > 0)] = i
            ready = ((seen > last) & (seen >= i - 4)).sum(axis=0) >= quorum
        else:
            ready = mask[:, i]
        hit = (i > last) & (i - last <= 15) & (m.v[:, i] > 0) & (m.dev[:, i] < 0) & ready
        chosen[:, i] = hit
        last[hit] = -100
    return np.nonzero(chosen)


def run(m, out):
    masks = flags(m)
    singles = list(masks.values())
    votes = sum(x.astype(int) for x in masks.values())
    masks.update({f"至少{k}项": votes >= k for k in range(1, 6)})
    cases = {"基准": None, **{label: select(m, mask) for label, mask in masks.items()}}
    cases.update({f"五分钟{k}项": select(m, singles, k) for k in range(2, 6)})
    summary = []
    annual = []
    trades = []
    baseline = {}
    accounts = []
    for label, entries in cases.items():
        e = Events(m, 150, False, entries=entries)
        for slip in (1, 2, 4):
            e.costs(slip)
            records = account(e, NONE, stop=80)
            key = dict(strategy=label, slip=slip)
            accounts.extend(
                dict(**key, date=r["date"], closed=r["closed"], net=r["net"], equity=r["equity"])
                for r in records
            )
            idx, unit, reason = e.play(50, 80)
            rows, qty, net, day = next(e.book((idx, unit, reason), NONE))
            active = np.zeros(m.n, bool)
            active[e.d[rows]] = True
            for j, q, pnl in zip(rows, qty, net, strict=True):
                d = e.d[j]
                trades.append(
                    dict(
                        **key,
                        date=str(m.days[d]),
                        buy_slot=e.i[j],
                        buy=e.buy[j],
                        sell_slot=idx[j],
                        reason=reason[j],
                        shares=q,
                        net=pnl,
                        down=bool(m.down[d]),
                    )
                )
            if entries is None:
                baseline[slip] = (active, day)
            prev, base = baseline[slip]
            equity = np.r_[CASH, CASH + day.cumsum()]
            common = active & prev
            summary.append(
                dict(
                    **key,
                    days=len(rows),
                    wins=(day > 0).sum(),
                    net=day.sum(),
                    down=active[m.down].sum(),
                    down_net=day[m.down].sum(),
                    down_losses=(day[m.down] < 0).sum(),
                    recent=day[m.years >= 2022].sum(),
                    drawdown_yuan=(np.maximum.accumulate(equity) - equity).max(),
                    worst=day.min(),
                    same=common.sum(),
                    same_delta=(day - base)[common].sum(),
                    skipped=base[~active].sum(),
                    added=day[~prev].sum(),
                    unclosed=(idx[rows] == 240).sum(),
                    marked=net[idx[rows] == 240].sum(),
                )
            )
            for y in np.unique(m.years):
                a = m.years == y
                annual.append(
                    dict(
                        **key,
                        year=y,
                        days=active[a].sum(),
                        wins=(day[a] > 0).sum(),
                        net=day[a].sum(),
                        down_net=day[a & m.down].sum(),
                    )
                )
    out.mkdir(parents=True, exist_ok=True)
    for name, data in [
        ("accounts", accounts),
        ("summary", summary),
        ("annual", annual),
        ("trades", trades),
    ]:
        pl.DataFrame(data).write_csv(out / f"{name}.csv", float_precision=6)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--out", type=Path, default=Path("data/user_data/reports/t0_bottom"))
    args = parser.parse_args()
    run(Market(args.root), args.out)
