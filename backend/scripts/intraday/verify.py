"""Fail on coverage or baseline drift before interpreting the ablations."""

import sys
from pathlib import Path

import polars as pl
from polars.testing import assert_frame_equal

from .experiments import EXPERIMENTS
from .history import universe


def verify(previous, current):
    total = 0
    for group in sorted({v[2] for v in universe().values()}):

        def read(root, kind, group=group):
            return pl.read_parquet(root / group / f"{kind}.parquet")

        assert_frame_equal(read(previous, "days"), read(current, "days"))
        trades = read(current, "trades")
        baseline = pl.col("mode") == "both"
        assert_frame_equal(
            read(previous, "trades").filter(baseline), trades.filter(baseline), check_exact=True
        )
        total += trades.filter(baseline).height
        if set(trades["mode"]) != set(EXPERIMENTS) or trades["net"].null_count():
            raise ValueError(f"{group} 缺配置或未估值")
        limited = trades.filter(pl.col("mode").is_in(["frequency", "combined"]))
        if (
            limited.filter(pl.col("start") < 60).height
            or limited.select("mode", "scope", "date", "symbol").is_duplicated().any()
        ):
            raise ValueError(f"{group} 降频失效")
        if trades.filter((pl.col("loss") > 400.00001) | (pl.col("cash") > 50000.00001)).height:
            raise ValueError(f"{group} 超出订单风险预算")
    print(f"Baseline matched {total} rows including single and basket scopes")


if __name__ == "__main__":
    verify(Path(sys.argv[1]), Path(sys.argv[2]))
