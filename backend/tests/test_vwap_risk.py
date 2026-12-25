import pytest

from app.services.free_realtime.vwap_risk import Ledger, Replay, Risk, plan


def test_cash_stop_and_lots():
    r = Risk()
    assert r.pool == 200000
    cfg = Replay(qty=100, inventory=0, asset="stock")
    for symbol, lot in [("MSFT.US", 1), ("00700.HK", 100)]:
        p = plan(symbol, cfg, r, Ledger(), 100, 0.1, "buy", "day")
        assert p.qty and p.qty % lot == 0 and p.cash <= r.order_limit and p.loss <= r.per_trade
        assert plan(symbol, cfg, r, Ledger(), 100, 1, "sell", "day").qty == 0
    assert not plan("600000.SH", cfg, r, Ledger(), 100, 1, "buy", "day").qty
    with pytest.raises(ValueError):
        Risk(pool=0)


def test_pool_reservations_loss_and_latch():
    cfg = Replay(qty=1, inventory=0)
    risk = Risk()
    state = Ledger(cash=199999)
    assert not plan("AAPL.US", cfg, risk, state, 100, 1, "buy", "day").qty
    state = Ledger(reserved=999)
    assert not plan("AAPL.US", cfg, risk, state, 100, 1, "buy", "day").qty
    for _ in range(3):
        state.settle(-10, risk)
    state.settle(500, risk)
    assert state.reason(risk) == "连续亏损熔断"
    state = Ledger()
    state.settle(-1000, risk)
    assert state.reason(risk) == "日亏损熔断"
    assert not plan("AAPL.US", cfg, risk, state, 100, 1, "buy", "day").qty


def test_iopv_timestamp_and_boundaries(tmp_path):
    from datetime import datetime

    from app.markets import CN_TZ
    from app.services.free_realtime.vwap_iopv import Reference, References
    from app.services.free_realtime.vwap_risk import premium_check

    dt = datetime(2026, 12, 24, 10, tzinfo=CN_TZ)
    now = int(dt.timestamp() * 1000)
    store = References(tmp_path)
    ref = store.add("513310.SH", Reference(value=100, ts_ms=now), now + 500)
    bars = {i: {"first_ts": now + i} for i in (0, 500)}
    store.history("513310.SH", dt.date(), bars)
    assert "ref" not in bars[0] and bars[500]["ref"] == ref
    assert premium_check(101, ref, now + 500, Risk())[1] == ""
    for price in (98, 102):
        assert premium_check(price, ref, now + 501, Risk())[1] == "折溢价超限"
    for ts in (now, now + 60001):
        assert premium_check(100, ref, ts, Risk())[1] == "缺少有效 IOPV"
    with pytest.raises(ValueError):
        store.add("513310.SH", Reference(value=100, ts_ms=now + 1000), now)
    cfg = Replay(qty=100, inventory=0, asset="etf_t0")
    assert not plan("513310.SH", cfg, Risk(), Ledger(), 100, 1, "buy", "day").qty
    assert (
        plan("513310.SH", cfg, Risk(), Ledger(), 100, 1, "buy", "day", ts=now + 500, ref=ref).qty
        > 0
    )


def test_combined_portfolio_and_time_order():
    from datetime import datetime

    from app.markets import US_TZ
    from app.services.free_realtime.vwap_replay import portfolio

    ts = int(datetime(2026, 12, 24, 9, 30, tzinfo=US_TZ).timestamp() * 1000)
    prices = [100] + [101, 99] * 9 + [101, 95, 99, 90, 89, 89]

    def bars(offset):
        return {
            i: dict(
                ts_ms=ts + i * 60000 + offset,
                first_ts=ts + i * 60000 + offset,
                c=x,
                o=100 if i == 22 else x,
                prev_close=100,
                first_volume=i * 100,
                volume=i * 100,
                name="test",
            )
            for i, x in enumerate(prices)
        }

    cfg = Replay(
        qty=1, inventory=0, trade_mode="day", risk=Risk(pool=10000, per_trade=900, daily=2000)
    )
    result = portfolio({"A.US": (cfg, bars(100), None), "B.US": (cfg, bars(0), None)})
    assert not result["A.US"]["trades"]
    assert result["A.US"]["rejections"]
    trade = result["B.US"]["trades"][0]
    assert trade["qty"] == 13 and trade["reason"] == "风险止损"


def test_config_cycle_and_date_rollover(tmp_path, monkeypatch):
    from datetime import datetime

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.markets import CN_TZ
    from app.services.free_realtime.vwap_book import CycleBook, Registration

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.custom import easyquotation_t_signal as t

    poll = t.TSignalPoller()
    monkeypatch.setattr(t, "POLLER", poll)
    app = FastAPI()
    app.include_router(t.router)
    c = TestClient(app)
    path = "/api/custom/t-signal/config"
    assert c.put(path, json={"risk": {"pool": 0}}).status_code == 400
    assert (
        c.put(path, json={"trade_mode": "day", "risk": {"pool": 90000}}).json()["risk"]["pool"]
        == 90000
    )
    assert t.load_config()["trade_mode"] == "day"
    sym = "513310.SH"
    monkeypatch.setattr(poll.positions(), "list_enabled_symbols", lambda: [sym])
    ts = int(datetime(2026, 12, 24, 10, tzinfo=CN_TZ).timestamp() * 1000)
    monkeypatch.setattr(t.time, "time", lambda: ts / 1000)
    for i in range(30):
        poll.intraday().append(sym, ts - (30 - i) * 60000, 100 + i % 2, i * 100, persist=False)
    sig = t.TSignal(
        kind="vwap_z",
        symbol=sym,
        name=sym,
        ts_ms=ts,
        price=100,
        prev_close=100,
        change_pct=0,
        detail="",
        severity="medium",
        side="buy",
        score=75,
        phase="open",
    )
    assert not poll._process_real([sig], {sym: {}}, t.load_config(), ts)
    assert not poll._real.symbol_day_budget
    assert (
        c.post(
            "/api/custom/t-signal/positions/513310.SH/iopv", json={"value": 100, "ts_ms": ts}
        ).status_code
        == 200
    )
    accepted = poll._process_real([sig], {sym: {}}, t.load_config(), ts)
    assert accepted[0].proposal["mode"] == "day"
    req = Registration(
        action="open", signal_ms=ts, price=100, order=Replay(qty=100, inventory=0, asset="etf_t0")
    )
    url = "/api/custom/t-signal/positions/513310.SH/cycle"
    assert c.post(url, json=req.model_dump(mode="json")).status_code == 200
    assert poll.book.account("2026-12-24").cash > 0
    assert c.post(url, json={"action": "close", "signal_ms": ts, "price": 88}).status_code == 200
    defaults = c.post(path + "/reset").json()
    assert defaults["risk"]["pool"] == 200000 and defaults["trade_mode"] == "base"
    resumed = CycleBook(tmp_path)
    assert resumed.account("2026-12-24").reason(Risk()) == "日亏损熔断"
    assert resumed.account("2026-12-25").reason(Risk()) == ""
