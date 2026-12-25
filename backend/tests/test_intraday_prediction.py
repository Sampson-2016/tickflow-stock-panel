from datetime import date
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from app.services.free_realtime.vwap_replay import net_at
from app.services.free_realtime.vwap_risk import Replay
from scripts.intraday.predict_report import inference
from scripts.intraday.prediction import alerts, control, returns


@pytest.mark.parametrize(
    ("symbol", "asset"), [("510300.SH", "etf"), ("600030.SH", "stock"), ("000001.SZ", "stock")]
)
def test_directional_costs_match_replay(symbol, asset):
    cfg = Replay(asset=asset, qty=100, inventory=100)
    for sign in (1, -1):
        px = 10.0
        target = px + 0.1 * sign
        gross, net = returns(symbol, cfg, px, target, sign)
        pnl, _ = net_at(
            symbol, cfg, px * (1 + sign * 0.0002), sign == 1, target * (1 - sign * 0.0002)
        )
        assert gross == pytest.approx(100)
        assert net == pytest.approx(10000 * pnl / (px * 100))


def test_control_excludes_self_missing_dates_and_end_of_day():
    days = [date(2025, 1, d) for d in range(1, 23)] + [date(2026, 1, 1)]
    opens = np.full((len(days), 240), 10.0)
    lengths = np.full(len(days), 240)
    lengths[-2] = 120
    opens[0, 124] = 11
    opens[1, 124] = 12
    out = control(opens, lengths, days, 5)
    assert out[0, 119] == pytest.approx(100)
    assert np.isnan(out[-1, 119]) and np.isnan(out[-2, 119])
    assert np.isnan(out[:, 235:]).all()


def test_alert_isolation(monkeypatch):
    from scripts.intraday import engine, experiments

    monkeypatch.setattr(engine, "Gate", lambda day: SimpleNamespace(accept=lambda i, d: i != 61))
    monkeypatch.setattr(
        experiments, "reject", lambda day, i, d, atr, mode, entered: mode == "combined" and i < 60
    )
    d = SimpleNamespace(kind="vwap_z", side="buy")
    day = SimpleNamespace(
        limit=64, min_qty=100, signals=[(i, d, 0.1) for i in (59, 61, 62, 63, 64)]
    )
    assert [(e[0], e[4]) for e in alerts(day)] == [
        ("both", 59),
        ("both", 62),
        ("both", 63),
        ("combined", 62),
    ]


def test_month_cluster_not_tick_count():
    t = pl.DataFrame(
        dict(
            group=["all"] * 4,
            month=[1, 1, 2, 2],
            gross=[1.0, 1.0, 3.0, 3.0],
            edge=[1.0, 1.0, 3.0, 3.0],
            net=[0.0, 0.0, 2.0, 2.0],
            filled=[True] * 4,
        )
    )
    row = inference(t, ["group"]).row(0, named=True)
    assert row["净均"] == 1 and row["净下限"] == pytest.approx(-0.96)
    assert row["净稳健正"] is False
