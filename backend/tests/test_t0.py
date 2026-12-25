from types import SimpleNamespace

import numpy as np
import pytest

from scripts.intraday import t0


def sample():
    c = np.full((1, 240), 10.0)
    dev = np.zeros_like(c)
    dev[:, 14:18] = -60
    dev[:, 20] = -55
    c[:, 14:17] = [9.93, 9.94, 9.95]
    return SimpleNamespace(
        c=c,
        n=1,
        v=c * 1e6,
        o=np.full_like(c, 10.0),
        h=c,
        l=c,
        dev=dev,
        filters={},
        upper=np.array([11.0]),
        lower=np.array([9.0]),
    )


def test_touch_and_wait():
    m = sample()
    assert t0.signals(m, 50, False)[1].tolist() == [14, 20]
    assert t0.signals(m, 50, True)[1].tolist() == [16]
    assert t0.streak(np.array([False, True, True])) == 2
    assert pytest.approx(0.000045) == t0.RATE


def test_exit_and_cash():
    m = sample()
    m.c[0, 15] = 9.94
    m.o[0, 16] = 9.9
    e = t0.Events(m, 50, False)
    e.costs(2)
    outcome = e.play(50, 50)
    assert outcome[0].tolist() == [16, 235]
    assert outcome[2].tolist() == ["止损", "尾盘"]
    a, b = e.book(outcome, t0.NONE)
    assert a[1][0] == 19900
    assert b[1][0] < a[1][0]
    assert b[3][0] == pytest.approx(a[2][0] + b[2][0])
    m.v[0, 16:] = 0
    e.costs(2)
    assert e.play(50, 50)[2][0] == "未平估值"


def test_no_future_filter_input():
    m = sample()

    def flags():
        return t0.risks(m.c, m.l, m.v, m.o, m.c, m.o)

    before = flags()
    m.c[:, 21:] = 1
    m.v[:, 21:] = 2
    for key, values in flags().items():
        np.testing.assert_array_equal(before[key][:, :21], values[:, :21])
