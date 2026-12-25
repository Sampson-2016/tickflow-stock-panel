import numpy as np

from app.services.free_realtime import intraday_vwap as vw
from scripts.intraday.history import candidates, screen, universe


def test_universe():
    assets = universe()
    assert len(assets) == 107 and sum(x[0] == "ETF" for x in assets.values()) == 7
    assert "000158.SZ" not in assets


def test_screen_never_drops_decisions():
    rng = np.random.default_rng(123)
    close = 10 + np.cumsum(rng.normal(0, 0.01, (16, 240)), axis=1)
    volume = rng.integers(1, 200, size=close.shape)
    vwap = np.cumsum(close * volume, axis=1) / np.cumsum(volume, axis=1)
    mask = screen(close, volume, vwap)
    filtered = set(
        zip(*candidates(close, volume, vwap, np.full_like(close, 0.02), mask), strict=True)
    )
    hits = 0
    for i, row in enumerate(close):
        pts = []
        for j, c in enumerate(row):
            pts.append(vw.Point(j, float(c), float(volume[i, j]), float(vwap[i, j]), j, 0.02))
            if vw.decide(pts):
                assert (i, j) in filtered
                hits += 1
    assert hits > 10


def test_inventory_and_same_minute(monkeypatch):
    from types import SimpleNamespace

    from app.services.free_realtime.vwap_risk import Replay
    from scripts.intraday import engine

    monkeypatch.setattr(engine.Gate, "__init__", lambda self, b: None)
    monkeypatch.setattr(engine.Gate, "accept", lambda *args: True)
    d = SimpleNamespace(kind="vwap_z", side="buy")
    b = SimpleNamespace(
        inventory=200,
        min_qty=100,
        limit=240,
        cfg=Replay(mode="managed", trade_mode="base", asset="stock", qty=100, inventory=200),
        o=[10] * 240,
        v=[2000] * 240,
        trades={},
        signals=[(i, d, 0.1) for i in (25, 26, 27, 28, 29, 31)],
    )
    b.trade = lambda i, d, atr, p: dict(
        start=i, stop=i + 2, cash=p.cash, loss=p.loss, net=1.0, closed=True
    )
    rows, _ = engine.run_day({"600030.SH": b}, "both", "single")
    assert [r["start"] for r in rows] == [25, 28]


def test_sparse_replay_matches_full_points():
    from datetime import date
    from types import SimpleNamespace

    from scripts.intraday.engine import STARTS, Day
    from scripts.intraday.history import indicators

    rng = np.random.default_rng(42)
    close = 20 + np.cumsum(rng.normal(0, 0.04, (9, 240)), axis=1)
    volume = rng.integers(0, 1000, size=close.shape).astype(float)
    volume *= 100000
    volume[:, 1:4] = 0
    fields = (close, close + 0.01, close - 0.01, close, volume, close * volume)
    length, avg, tr, mask = indicators(fields, np.ones_like(close, dtype=bool))
    events = {i: [] for i in range(len(close))}
    for i, j in zip(*candidates(close, volume, avg, tr, mask), strict=True):
        events[i].append(int(j))
    inst = SimpleNamespace(
        days=[date(2025, 1, 7)] * 9,
        symbol="600030.SH",
        name="中信证券",
        fields=fields,
        avg=avg,
        tr=tr,
        begin=np.argmax(avg > 0, axis=1),
        events=events,
        etf=False,
        length=length,
    )
    from app.custom.easyquotation_t_signal import POLLER
    from app.services.free_realtime.vwap_replay import simulate
    from scripts.intraday.engine import run_day

    kinds = set()
    fills = 0
    for i in range(1, 9):
        day = Day(inst, i)
        bars = [
            dict(ts_ms=day.zero + t * 60000, c=c, h=c + 0.01, l=c - 0.01, volume=v)
            for t, c, v in zip(STARTS, close[i].tolist(), volume[i].cumsum().tolist(), strict=True)
        ]
        pts = []
        expected = []
        for p in vw.points(inst.symbol, bars):
            pts.append(p)
            d = vw.decide(pts)
            if d and p.index < 229:
                kinds.add(d.kind)
                expected.append((p.index + 1, d, vw.atr(pts)))
        assert day.signals == expected
        for bar in bars:
            bar.update(
                first_ts=bar["ts_ms"],
                first_volume=bar["volume"],
                o=bar["c"],
                prev_close=day.prev,
                name=day.name,
            )
        mapping = dict(enumerate(bars))
        reference = simulate(day.sym, day.cfg, mapping, POLLER.replay_gate(day.sym, mapping))
        actual, _ = run_day({day.sym: day}, "both", "single")
        assert [r["net"] for r in actual if r["closed"]] == [r["net"] for r in reference["trades"]]
        fills += len(actual)
    assert fills > 0
    assert len(kinds) == 2


def test_experiment_filters_use_completed_bars_and_open():
    from types import SimpleNamespace

    from app.services.free_realtime.vwap_risk import Replay
    from scripts.intraday.experiments import reject

    b = SimpleNamespace(
        sym="600030.SH",
        cfg=Replay(asset="stock", qty=100, inventory=100),
        o=[10.0] * 61,
        c=[10 + (0.01 if i % 2 else 0) for i in range(60)],
        tr=[0.01] * 60,
        avg=[10.01] * 60,
    )
    d = SimpleNamespace(kind="vwap_z", side="buy")
    assert reject(b, 59, d, 0.01, "frequency", False) == "frequency"
    assert reject(b, 60, d, 0.01, "frequency", True) == "frequency"
    assert reject(b, 60, d, 0.01, "regime", False) is None
    assert reject(b, 60, d, 0.01, "cost", False) == "cost"
    b.avg[-1] = 10.05
    assert reject(b, 60, d, 0.01, "combined", False) is None
    b.tr[-1] = 0.04
    assert reject(b, 60, d, 0.01, "combined", False) == "shock"
    assert reject(b, 60, d, 0.01, "both", True) is None
    b.tr[-1] = 0.01
    b.c = [9.41 + i * 0.01 for i in range(60)]
    assert reject(b, 60, d, 0.01, "regime", False) == "not_range"
    d.kind = "vwap_pullback"
    assert reject(b, 60, d, 0.01, "regime", False) is None
    d.side = "sell"
    assert reject(b, 60, d, 0.01, "regime", False) == "not_trend"


def test_experiment_exit_and_risk_are_symmetric():
    from types import SimpleNamespace

    from scripts.intraday.experiments import adaptive_exit, risk_atr

    assert risk_atr(2) * vw.PROFILES["cn"].stop == 4.5
    for side, sign in (("buy", 1), ("sell", -1)):
        pos = dict(side=side, price=10, atr=1, start=60)

        def check(move, index=61, net=1, pos=pos, sign=sign):
            return adaptive_exit(pos, SimpleNamespace(price=10 + sign * move, index=index), net)

        assert check(-2.25) == "风险止损"
        assert check(2) is None
        assert check(1) == "移动退出"
        assert check(3, net=-1) is None
        assert check(3) == "波动止盈"
        assert check(2.5, 104) == "时间退出"
        assert check(2.5, 234) == "尾盘退出"
