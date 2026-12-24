from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
from app.markets import CN_TZ, US_TZ
from app.services.free_realtime import intraday_vwap as v
from app.services.free_realtime.scheduler import FreeRealtimeScheduler
from app.services.free_realtime.store import RealtimeStore
from app.services.free_realtime.vwap_replay import Replay, fee, simulate


@pytest.fixture
def t(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.custom import easyquotation_t_signal

    return easyquotation_t_signal


def stamp(hour, minute, tz=CN_TZ):
    return int(datetime(2026, 12, 22, hour, minute, tzinfo=tz).timestamp() * 1000)


def test_lunch_and_late_label(t, tmp_path):
    tracker = t.OutcomeTracker(tmp_path)
    store = t.IntradayKlineStore()
    sym = "600000.SH"
    tracker.track(dict(ts_ms=stamp(11, 25), symbol=sym, kind="grid", price=10, side="buy"))
    store.append(sym, stamp(13, 1), 11)
    store.append(sym, stamp(13, 10), 12)
    tracker.settle(store, stamp(13, 11))
    assert tracker._records[0]["r5"] is None
    assert tracker._records[0]["r15"] == 20
    tracker = t.OutcomeTracker(tmp_path)
    store = t.IntradayKlineStore()
    store.append(sym, stamp(13, 25), 13)
    tracker.settle(store, stamp(13, 26))
    assert tracker._records[0]["r15"] == 20
    assert len(tracker._records) == 1
    assert t.OutcomeTracker(tmp_path)._records[0]["r30"] == 30


def test_us_session(t):
    store = t.IntradayKlineStore()
    for h in (10, 12):
        store.append("AAPL.US", stamp(h, 0, US_TZ), 123)
    assert len(store.list_today("AAPL.US")) == 2
    assert t._minute_of_day(stamp(10, 0, US_TZ), "AAPL.US") == 600


@pytest.mark.parametrize("sym", ["600000.SH", "00700.HK", "AAPL.US"])
@pytest.mark.parametrize("kind", v.KINDS)
@pytest.mark.parametrize("direction", [1, -1])
def test_live_and_replay_share_signal(t, sym, kind, direction):
    prices = [100] + (
        [101, 99] * 9 + [101, 95, 99] if kind == "vwap_z" else [*range(100, 119), 109, 112]
    )
    base = stamp(9, 30, US_TZ if sym.endswith("US") else CN_TZ)
    store = t.IntradayKlineStore()
    for i, x in enumerate(prices):
        store.append(
            sym, base + i * v.MINUTE, 100 + (x - 100) * direction, i * 100 - (50 if i == 20 else 0)
        )
    when = base + 22 * v.MINUTE
    store.append(sym, when, 100, 2200)
    evaluator = t.SignalEvaluator(bar_store=store)
    cfg = {**t.DEFAULT_CONFIG, "strategies": [kind]}
    quotes = {sym: dict(now=100, close=100, volume=2200)}
    signals = evaluator.evaluate(quotes, cfg, when)
    assert [(s.kind, s.side) for s in signals] == [(kind, "buy" if direction == 1 else "sell")]
    assert not evaluator.evaluate(quotes, cfg, when + 3000)
    store.append(sym, when + 10000, 102, 2220)
    store.append(sym, when + v.MINUTE, 101, 2300)
    bars = {
        i: {
            **b,
            "first_ts": base + i * v.MINUTE,
            "first_volume": i * 100,
            "prev_close": 100,
            "name": "Test",
        }
        for i, b in enumerate(store.list_today(sym))
    }
    cfg = Replay(qty=100, inventory=100, hold=1, slippage=0)
    trade = simulate(sym, cfg, bars)["trades"][0]
    assert trade["kind"] == kind
    assert trade["signal"] == "09:51" and trade["entry_time"] == "09:52:00"
    assert trade["entry"] == 100 and trade["exit"] == 101
    assert trade["net"] == pytest.approx(100 * direction - trade["fees"])
    if sym.endswith(".US"):
        assert trade["fees"] == 2
    if sym.endswith(".SH"):
        bars[22]["o"] = 110 if direction == 1 else 90
        assert not simulate(sym, cfg, bars)["trades"]
        bars[22]["o"] = 100
    if direction == -1 or sym.endswith(".SH"):
        assert not simulate(sym, cfg.model_copy(update={"inventory": 0}), bars)["trades"]
    del bars[23]
    assert simulate(sym, cfg, bars)["unresolved"]
    del bars[15]
    assert simulate(sym, cfg, bars)["signals"] == 0


def test_fees():
    cfg = Replay(qty=100, inventory=100)
    for sym, cost in [
        ("600000.SH", 7.882),
        ("000001.SZ", 7.682),
        ("920000.BJ", 9.1),
        ("00700.HK", 24.54),
        ("MSFT.US", 2),
    ]:
        assert sum(fee(sym, cfg, 10000, sell) for sell in (False, True)) == pytest.approx(cost)
    assert fee("000001.SZ", cfg.model_copy(update={"all_in": True}), 1000, False) == pytest.approx(
        0.08
    )
    assert fee("510300.SH", cfg.model_copy(update={"asset": "etf"}), 10000, False) == pytest.approx(
        0.85
    )
    assert fee(
        "110000.SH", cfg.model_copy(update={"asset": "bond"}), 10000, False
    ) == pytest.approx(0.9)
    assert fee("00700.HK", cfg, 10001, False) == pytest.approx(13.270177)


def test_backtest_api(t, tmp_path, monkeypatch):
    store = RealtimeStore(tmp_path)
    app = FastAPI()
    app.include_router(t.router)
    monkeypatch.setattr(
        FreeRealtimeScheduler, "get_instance", lambda: SimpleNamespace(store=lambda: store)
    )
    client = TestClient(app)
    url = "/api/custom/t-signal/positions/600000.SH/vwap-replay"
    cfg = {"qty": 100, "inventory": 100, "hold": 1, "slippage": 0}
    assert client.post(url, json=cfg).json()["days"] == []
    assert client.post(url, json={**cfg, "inventory": 0}).status_code == 400
    assert client.post(url, json={**cfg, "hold": 0}).status_code == 422
    assert client.post(url.replace("600000.SH", "bad"), json=cfg).status_code == 400
    prices = [100] + [101, 99] * 9 + [101, 95, 99, 100, 101]
    rows = [
        dict(
            symbol="600000.SH",
            ts_ms=stamp(9, 30) + i * 60000,
            last_price=x,
            prev_close=100,
            name="Test",
            source="sina",
            volume=i * 100 - (50 if i == 20 else 0),
            trade_date=date(2024, 12, 23),
            asset_type="stock",
        )
        for i, x in enumerate(prices)
    ]
    for r in rows:
        r["ts_ms"] -= int((date(2026, 12, 22) - r["trade_date"]).total_seconds() * 1000)
    df = pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)
    store.append(df, kind="mock")
    assert not client.post(url, json=cfg).json()["days"]
    store.append(df, kind="real")
    result = client.post(url, json=cfg).json()
    assert result["count"] == 1 and result["wins"] == 1
    assert result["net"] == pytest.approx(100 - result["fees"])
    assert not client.post(url, json={**cfg, "end": "2024-12-22"}).json()["days"]


def test_labels_no_forward_fill(t, tmp_path):
    tracker = t.OutcomeTracker(tmp_path)
    store = t.IntradayKlineStore()
    sym = "600000.SH"
    tracker.track(dict(ts_ms=stamp(10, 0), symbol=sym, kind="grid", price=10, side="buy"))
    store.append(sym, stamp(10, 16), 11)
    tracker.settle(store, stamp(10, 17))
    assert tracker._records[0]["hit"] is None
    assert tracker._records[0]["r15"] is None
    assert v.target_minute("00700.HK", stamp(11, 55), 15) == stamp(13, 10) // 60000
    assert v.target_minute(sym, stamp(14, 55), 15) is None
    assert v.slot("AAPL.US", stamp(9, 29, US_TZ)) is None
