"""Forward event study. Never use the managed exit to label a signal."""

import argparse
import json
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

HORIZONS = (5, 15, 30, 60)
MODES = ("both", "combined")


def alerts(day):
    from .engine import Gate
    from .experiments import reject

    for mode in MODES:
        gate = Gate(day)
        for i, d, atr in day.signals:
            if i >= day.limit:
                continue
            if not reject(day, i, d, atr, mode, False) and gate.accept(i, d):
                yield (mode, "signal", d.kind, d.side, i, day.min_qty, None)
                if mode == "combined":
                    break


def control(opens, lengths, days, h):
    """Leave-one-day-out unconditional return at the same clock time and symbol/year."""
    import numpy as np

    out = np.full_like(opens, np.nan)
    years = np.asarray([d.year for d in days])
    for year in np.unique(years):
        idx = years == year
        a = opens[idx]
        ok = np.arange(240 - h) + h < lengths[idx, None]
        ret = (
            np.divide(a[:, h:] - a[:, :-h], a[:, :-h], where=ok, out=np.zeros_like(a[:, :-h]))
            * 10000
        )
        n = ok.sum(axis=0) - 1
        out[idx, :-h] = np.divide(
            ret.sum(axis=0) - ret, n, where=ok & (n >= 20), out=np.full_like(ret, np.nan)
        )
    return out


def returns(s, cfg, px, target, sign):
    """Per-share CN fees are proportional for these assets. Normalize to unadjusted entry."""
    import numpy as np

    from app.services.free_realtime.vwap_risk import fee

    bfee = fee(s, cfg, 1, False)
    sfee = fee(s, cfg, 1, True)
    slip = cfg.slippage / 10000
    entry = px * (1 + sign * slip)
    gross = sign * (target - px) / px * 10000
    exit_px = target * (1 - sign * slip)
    fees = entry * np.where(sign > 0, bfee, sfee) + exit_px * np.where(sign > 0, sfee, bfee)
    net = (sign * (exit_px - entry) - fees) / px * 10000
    return gross, net


def study(job):
    import numpy as np
    import polars as pl

    from .engine import Day, Instrument, universe

    s, root, old, out = job
    group = universe()[s][2]
    prior = old / group
    inst = Instrument(root, s)
    if inst.quality != json.loads((prior / "audit.json").read_text())["quality"][s]:
        raise ValueError(f"{s} input snapshot differs")
    recorded = pl.read_parquet(
        prior / "trades.parquet",
        columns=["date", "symbol", "mode", "scope", "kind", "side", "start", "qty", "entry"],
    ).filter((pl.col("symbol") == s) & pl.col("mode").is_in(MODES))
    by_day = {}
    for dt, _, *event in recorded.iter_rows():
        by_day.setdefault(dt, []).append(event)
    end = date(2026, 8, 20 if inst.etf else 6)
    rows = []
    for j, dt in enumerate(inst.days):
        if not j or dt > end or j not in inst.events:
            continue
        day = Day(inst, j)
        events = by_day.pop(dt, [])
        if day.signals:
            events.extend(alerts(day))
        for mode, scope, kind, side, i, qty, entry in events:
            if i >= day.limit:
                continue
            buy = side == "buy"
            price = day.price(i, buy, qty)
            if scope != "signal" and price != entry:
                raise ValueError(f"{s} entry mismatch")
            mask = 0
            if price is not None:
                for k, h in enumerate(HORIZONS):
                    if day.price(i + h, not buy, qty) is not None:
                        mask |= 1 << k
            rows.append((j, mode, scope, kind, side, i, qty, mask))
    if by_day:
        raise ValueError(f"{s} missing sessions")
    base = pl.DataFrame(
        rows, schema=["j", "mode", "scope", "kind", "side", "start", "qty", "mask"], orient="row"
    )
    j = base["j"].to_numpy()
    i = base["start"].to_numpy()
    sign = np.where(base["side"].to_numpy() == "buy", 1, -1)
    o = inst.fields[0]
    px = o[j, i]
    lengths = inst.length.copy()
    lengths[np.asarray([dt > end for dt in inst.days])] = 0
    frames = []
    for k, h in enumerate(HORIZONS):
        valid = i + h < inst.length[j]
        target = o[j, np.minimum(i + h, 239)]
        gross, net = returns(s, day.cfg, px, target, sign)
        ref = control(o, lengths, inst.days, h)[j, i]
        frames.append(
            base.with_columns(
                pl.lit(h).alias("h"),
                pl.Series("date", np.asarray(inst.days, dtype="datetime64[D]")[j]),
                pl.Series("gross", np.where(valid, gross, np.nan), nan_to_null=True),
                pl.Series("net", np.where(valid, net, np.nan), nan_to_null=True),
                pl.Series("edge", gross - sign * ref, nan_to_null=True),
                pl.Series("filled", (base["mask"].to_numpy() & (1 << k)) != 0),
            ).drop("mask", "j")
        )
    pl.concat(frames).write_parquet(out / f"{s}.parquet")
    print(s, len(rows), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, POLARS_MAX_THREADS="2", OPENBLAS_NUM_THREADS="1")
        from .history import universe

        with ProcessPoolExecutor(args.workers) as pool:
            list(pool.map(study, [(s, args.root, args.prior, args.out) for s in universe()]))


if __name__ == "__main__":
    main()
