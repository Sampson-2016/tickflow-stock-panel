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
        [101, 99] * 9 + [101, 95, 99] if kind == "vwap_z" else [*range(100, 119), 115, 116]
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


def test_managed_defaults_and_short_days(t):
    t.save_config({"managed_vwap": False})
    assert t.reset_config()["managed_vwap"]
    assert Replay(qty=10, inventory=0).mode == "managed"
    for sym, tz, end in [("AAPL.US", US_TZ, 13), ("00700.HK", CN_TZ, 12)]:
        ts = int(datetime(2026, 12, 24, end, tzinfo=tz).timestamp() * 1000)
        assert v.slot(sym, ts) is None
        assert v.slot(sym, ts - 60000) == (end * 60 - 571)
        assert t.signal_budget(sym, ts - 60000, -1)[2] is None


def test_local_pullback_delayed():
    prices = [*range(100, 119), 115, 115, 116]
    pts = [v.Point(i * 60000, x, 100, 90 + i / 3, i, 1) for i, x in enumerate(prices)]
    assert v.decide(pts, legacy=True) is None
    assert v.decide(pts).kind == "vwap_pullback"
    assert not v.decide(pts[:-1])


def test_cycle_api_exit_ignores_budget_restart_and_manual_fill(t, tmp_path, monkeypatch):
    from app.services.free_realtime.vwap_book import CycleBook

    poll = t.TSignalPoller()
    monkeypatch.setattr(t, "POLLER", poll)
    app = FastAPI()
    app.include_router(t.router)
    client = TestClient(app)
    sym = "600000.SH"
    url = f"/api/custom/t-signal/positions/{sym}/cycle"
    monkeypatch.setattr(poll.positions(), "list_enabled_symbols", lambda: [sym])
    now = stamp(10, 0)
    monkeypatch.setattr(t.time, "time", lambda: now / 1000)
    for i in range(30):
        poll.intraday().append(
            sym, stamp(9, 30) + i * v.MINUTE, 100 + i % 2, 100 * i, persist=False
        )
    data = dict(action="open", signal_ms=now, price=100, order=dict(qty=100, inventory=100))
    sig = t.TSignal(
        symbol=sym,
        name=sym,
        ts_ms=now,
        price=100,
        prev_close=100,
        change_pct=0,
        kind="vwap_z",
        severity="medium",
        side="buy",
        phase="open",
        source="mock",
        detail="",
        score=75,
    )
    poll.signal_store().append(sig)
    assert client.post(url, json=data).status_code == 400
    sig.source = "real"
    poll.signal_store().append(sig)
    assert client.post(url, json=data).json()["active"]
    assert client.post(url, json=data).status_code == 400
    poll.book = CycleBook(tmp_path)
    poll._real.symbol_day_budget["2026-12-22|" + sym] = 8
    poll.intraday().append(sym, now, 97, 3000, persist=False)
    now += v.MINUTE
    quotes = {sym: dict(now=97, close=100)}
    accepted = poll._process_real([sig], quotes, t.DEFAULT_CONFIG, now)
    assert [(s.phase, s.side) for s in accepted] == [("exit", "sell")]
    assert "风险止损" in accepted[0].detail
    assert not poll._process_real([sig], quotes, t.DEFAULT_CONFIG, now)
    assert poll._real.symbol_day_budget["2026-12-22|" + sym] == 8
    assert poll.book.snapshot()[sym]["active"]
    closed = dict(action="close", price=97, signal_ms=data["signal_ms"])
    assert client.post(url, json=closed).json()["net"] < -300
    assert client.post(url, json=closed).status_code == 400
    poll.intraday().append(sym, now, 98, 3100, persist=False)
    now += v.MINUTE
    sig.ts_ms = now
    poll.signal_store().append(sig)
    assert "昨日可卖" in client.post(url, json={**data, "signal_ms": now}).json()["detail"]


@pytest.mark.parametrize("symbol,timeout", [("600000.SH", 45), ("00700.HK", 45), ("AAPL.US", 60)])
@pytest.mark.parametrize("side,sign", [("buy", 1), ("sell", -1)])
def test_managed_exit_reasons(symbol, timeout, side, sign):
    from app.services.free_realtime.vwap_replay import exit_check

    cfg = Replay(qty=100, inventory=100)
    pos = dict(price=100, kind="vwap_pullback", side=side, start=22, peak=0, trough=0, atr=1)

    def at(price, i):
        return exit_check(symbol, cfg, pos, [v.Point(stamp(10, 0), price, 100, 100, i)])

    assert at(100 + sign, 22) is None
    assert at(100 + 0.3 * sign, 23) == "移动止盈"
    pos["peak"] = 0
    assert at(100, 21 + timeout) == "时间退出"
    assert at(100 - 2 * sign, 22) == "风险止损"
    assert at(100, sum(b - a for a, b in v.sessions(symbol)) - 6) == "尾盘退出"


def test_compare_legacy_and_zero_inventory():
    from app.services.free_realtime.vwap_replay import summary

    sym = "513310.SH"
    cfg = Replay(asset="etf_t0", qty=10000, inventory=0)
    prices = [100] + [101, 99] * 9 + [101, 95, 99, 96, 95, 95]
    bars = {}
    for i, x in enumerate(prices):
        ts = stamp(9, 30) + i * v.MINUTE
        bars[i] = dict(
            ts_ms=ts,
            first_ts=ts,
            c=x,
            o=100 if i == 22 else x,
            prev_close=100,
            first_volume=i * 100,
            volume=i * 100,
            name="ETF",
        )
    managed = simulate(sym, cfg, bars)
    assert managed["trades"][0]["reason"] == "风险止损"
    assert managed["trades"][0]["exit_time"] == "09:53:00"
    assert summary([managed])["closure"] == 1
    old = simulate(sym, cfg.model_copy(update={"mode": "legacy"}), bars)
    assert summary([old])["closure"] == 0
    assert summary([old])["marked"] is None
    bars[23]["first_volume"] = bars[22]["volume"]
    assert simulate(sym, cfg, bars)["unresolved"]
    assert (
        summary([simulate(sym, cfg.model_copy(update={"asset": "etf"}), bars)])["closure"] is None
    )


def test_preview_cooldown_and_isolation(t):
    poll = t.TSignalPoller()
    bars = {
        i: dict(
            ts_ms=stamp(10, i),
            first_ts=stamp(10, i),
            prev_close=100,
            first_volume=i * 10,
            h=101,
            l=99,
            c=100,
            o=100 + i,
            volume=i * 10 + 5,
        )
        for i in (0, 1, 6)
    }
    allow = poll.replay_gate("600000.SH", bars)
    before = poll._real.gate.snapshot()
    buy = v.Decision("vwap_z", "buy", 0, 0, 0)
    sell = v.Decision("vwap_z", "sell", 0, 0, 0)
    assert allow(buy, 0)
    assert not allow(sell, 1)
    assert allow(sell, 6)
    assert poll._real.gate.snapshot() == before
    assert not poll.signal_store().list_recent()
    assert poll._pending_rollback is None


def test_legacy_deep_pullback_and_auxiliary_confirmation():
    bars = [
        dict(ts_ms=stamp(9, 30) + i * v.MINUTE, c=x, volume=i * 100 - (50 if i == 20 else 0))
        for i, x in enumerate([100, *range(100, 119), 109, 112])
    ]
    pts = list(v.points("600000.SH", bars))
    assert v.decide(pts, legacy=True).kind == "vwap_pullback"
    assert not v.decide(pts)
    falling = [v.Point(i, 100 - i, 100, 100, i) for i in range(19)]
    assert v.evidence([*falling, v.Point(19, 60, 50, 100, 19)], 1) == (
        "RSI极值",
        "布林越界",
        "量价背离",
    )


def test_bad_cycle_file_is_preserved(tmp_path):
    from app.services.free_realtime.vwap_book import CycleBook, Registration

    path = tmp_path / "user_data" / "vwap_cycles.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"AAPL.US":{"active":true}}')
    book = CycleBook(tmp_path)
    assert book.error
    with pytest.raises(ValueError, match="读取失败"):
        book.register("AAPL.US", Registration(action="close", signal_ms=1, price=5), 2)
    assert path.read_text() == '{"AAPL.US":{"active":true}}'
