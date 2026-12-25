import numpy as np
import polars as pl
import pytest

from app.services.free_realtime.vwap_replay import net_at
from app.services.free_realtime.vwap_risk import Replay
from scripts.intraday.slippage import coefficients, config, stats, summary, threshold


@pytest.mark.parametrize(
    ("symbol", "cost"), [("159915.SZ", 0.9), ("600030.SH", 6.8), ("000725.SZ", 6.6)]
)
def test_inclusive_costs(symbol, cost):
    a, b = coefficients(symbol, 0, 1, True)
    assert a == pytest.approx(-cost)
    assert b > 0
    assert not Replay(asset="stock", inventory=100, qty=100).all_in
    for sign in (1, -1):
        px, target = 12.75, 12.93
        a, b = coefficients(symbol, sign * (target - px) / px * 10000, sign, True)
        for x in (0, 1.5, 2, 12):
            cfg = config(symbol, True)
            pnl, _ = net_at(
                symbol, cfg, px * (1 + sign * x / 10000), sign == 1, target * (1 - sign * x / 10000)
            )
            assert a - b * x == pytest.approx(pnl / (px * cfg.qty) * 10000)


def test_break_even_and_stability():
    dates = np.arange("2022-01", "2025-01", dtype="datetime64[M]").astype("datetime64[D]")
    a = np.repeat([2.0, 6.0, 10.0], 12)
    b = np.full_like(a, 2)
    assert threshold(a, b, dates, "净均") == pytest.approx(3, abs=1e-5)
    assert threshold(a, b, dates, "联合") == pytest.approx(1, abs=1e-5)
    assert threshold(-a, b, dates, "最差年") is None


def test_cluster_matches_focus():
    dates = np.repeat(
        np.arange("2022-01", "2025-01", dtype="datetime64[M]").astype("datetime64[D]"), 2
    )
    a = np.arange(len(dates), dtype=float)
    b = 2 + a / 10000
    t = pl.DataFrame(
        {"date": dates, "gross": a + 1, "zero": a, "slope": b, "group": ["a"] * len(a)}
    )
    row = summary(t, ["group"]).row(0, named=True)
    for x in (0, 2, 5):
        s = stats(a - x * b, dates)
        assert row[f"净{x}"] == pytest.approx(s["净均"])
        assert row[f"净{x}"] - 1.96 * row[f"误差{x}"] == pytest.approx(s["下限"])
