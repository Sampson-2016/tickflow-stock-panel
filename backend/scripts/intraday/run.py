"""Offline replay. Use a fresh output directory for each run."""

import argparse
import json
import os
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path


def replay(job):
    group, root, out, experiments = job
    import polars as pl

    from .engine import MODES, Day, Instrument, run_day, universe
    from .experiments import EXPERIMENTS

    target = out / group
    target.mkdir()
    inst = [Instrument(root, s) for s, v in universe().items() if v[2] == group]
    dates = defaultdict(list)
    coverage = []
    for x in inst:
        end = date(2026, 8, 20 if x.etf else 6)
        for i, day in enumerate(x.days):
            if day > end:
                continue
            coverage.append((x.symbol, day, int(x.length[i])))
            if i and i in x.events:
                dates[day].append((x, i))
    trades = []
    counts = Counter()
    for day in sorted(dates):
        active = {}
        for x, i in dates[day]:
            b = Day(x, i)
            if b.signals:
                active[x.symbol] = b
        for mode in EXPERIMENTS if experiments else MODES:
            for scope, book in [("single", {s: b}) for s, b in active.items()] + [
                ("basket", active)
            ]:
                rows, rejects = run_day(book, mode, scope)
                trades.extend(rows)
                for reason, n in rejects.items():
                    counts[f"{mode}/{scope}/{reason}"] += n
    pl.DataFrame(coverage, schema=["symbol", "date", "minutes"], orient="row").write_parquet(
        target / "days.parquet"
    )
    pl.DataFrame(trades, infer_schema_length=None).write_parquet(target / "trades.parquet")
    (target / "audit.json").write_text(
        json.dumps(
            dict(quality={x.symbol: x.quality for x in inst}, rejected=counts),
            ensure_ascii=False,
            indent=2,
        )
    )
    print(group, len(trades), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.home() / "Documents/stock-data")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--experiments", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, POLARS_MAX_THREADS="2", OPENBLAS_NUM_THREADS="1")
        from .history import universe

        with ProcessPoolExecutor(args.workers) as pool:
            list(
                pool.map(
                    replay,
                    [
                        (g, args.root, args.out, args.experiments)
                        for g in sorted({v[2] for v in universe().values()})
                    ],
                )
            )


if __name__ == "__main__":
    main()
