from types import SimpleNamespace

import numpy as np
import pytest

from scripts.intraday.swing import CAPITAL
from scripts.intraday.swing_portfolio import (
    DD,
    ERC,
    WIDTH,
    Controls,
    drawdown_scale,
    equal_risk,
    market_width,
    windows,
)


def test_drawdown_limits_and_gradual_release():
    for loss, level in [(0, 1), (0.04, 0.6), (0.06, 0.3), (0.08, 0)]:
        assert drawdown_scale([CAPITAL * (1 - loss)], 1) == level
    assert drawdown_scale([CAPITAL * 0.9] * 60, 0) == pytest.approx(0.1)


def test_breadth_excludes_gaps_and_future():
    p = SimpleNamespace(
        price=np.tile(np.arange(1, 64)[:, None], (1, 21)).astype(float),
        eligible=np.ones((63, 21), bool),
        observe=np.ones((63, 21), bool),
    )
    p.price[:, 0] *= -1
    p.observe[55, 0] = False
    width = market_width(p)
    assert width[54] == pytest.approx(20 / 21)
    assert width[55] == 1
    p.price[62] = -100
    assert market_width(p)[61] == width[61]
    r = Controls(WIDTH, (None, np.ones(63), None, None), np.r_[np.zeros(61), 0.4, 0.8])
    assert [r.size(i) for i in (61, 62, 63)] == [0.25, 0.6, 1]


def test_erc_weighted_risk_and_historical_prices_only():
    cov = np.array([[4.0, 1.0, 0.0], [1.0, 2.0, 0.2], [0.0, 0.2, 1.0]])
    x = equal_risk(cov)
    assert x.sum() == pytest.approx(1.0)
    assert np.ptp(x * (cov @ x)) < 1e-7
    r = Controls(ERC, (None, None, None, None), None)
    p = SimpleNamespace(price=np.array([[100.0 + (k % 2), 100.0 + 5 * (k % 2)] for k in range(64)]))
    w = r.ticket(p, 61, [0, 1], {}, set(), 100, 5)
    assert 100 < w <= 150
    p.price[61:] = 5.0
    assert r.ticket(p, 61, [0, 1], {}, set(), 100, 5) == w


def test_deferred_reduction_persists():
    rules = Controls(DD, (None, np.ones(80), np.ones((80, 2)), None), np.ones(80))
    p = SimpleNamespace(price=np.full((80, 2), 10.0))
    p.price[63, 0] = 9.0
    pos = {j: (9000, 90000, 61) for j in (0, 1)}
    rules.prepare(p, 64, [CAPITAL * 0.95], pos, 10)
    assert rules.exit(p, 64, 0, 61, 10) == "回撤减仓"
    assert rules.exit(p, 65, 0, 61, 10) == "回撤减仓"
    assert rules.exit(p, 64, 1, 61, 10) is None


def test_rolling_windows_carry_previous_year_end():
    days = np.arange("2010-01-01", "2016-09-01", dtype="datetime64[D]")
    result = windows(days, 100 * 1.17 ** (np.arange(len(days)) / 365.2425), "test")
    assert len(result) == 3 and all(r["达标"] == "是" for r in result)


def test_risk_budget_recomputed_for_substitute():
    from scripts.intraday.swing_portfolio import FrozenTickets

    panel = SimpleNamespace(
        price=np.array([[100.0 + k % 2, 100.0 + 4 * (k % 2), 100.0 + k % 2] for k in range(61)])
    )
    args = ERC, (None, None, None, None), None
    dynamic = Controls(*args)
    static = FrozenTickets(*args)
    static.prepare(panel, 61, [], {}, 10)
    for r in (dynamic, static):
        assert r.ticket(panel, 61, [0, 1, 2], {}, set(), 100, 2) > 100
    assert dynamic.ticket(panel, 61, [1, 2], {}, set(), 100, 2) < static.ticket(
        panel, 61, [1, 2], {}, set(), 100, 2
    )
