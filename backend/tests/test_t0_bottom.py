from types import SimpleNamespace

import numpy as np

from scripts.intraday.t0_bottom import flags, select


def sample():
    c = np.ones((1, 240)) * 10
    return SimpleNamespace(
        n=1, c=c, l=c.copy(), h=c.copy(), v=c.copy(), dev=c * -120, market=c.copy()
    )


def test_confirm_window_and_votes():
    m = sample()
    m.dev[0, 14] = -151
    votes = np.zeros_like(m.c)
    votes[0, [14, 17, 19, 30]] = 2
    assert select(m, votes >= 2)[1].tolist() == [17]
    assert not select(m, votes >= 3)[1].size
    m.v[0, 17:20] = 0
    assert not select(m, votes >= 2)[1].size


def test_features_and_prefix():
    m = sample()
    m.c[0, 17:21] = [9.94, 9.93, 9.92, 9.911]
    m.v[0, 18:21] = 4
    m.market[0, 17] = 9.98
    m.market[0, 19] = 9.99
    m.l[0, 14] = 9.9
    m.l[0, 17:21] = [9.94, 9.93, 9.92, 9.905]
    values = flags(m)
    assert [x[0, 20] for x in values.values()] == [True, True, True, False, True]
    m.c[0, 21] = 10.01
    assert flags(m)["突破"][0, 21]
    m.l[0, 21:] = 1
    for key, x in flags(m).items():
        np.testing.assert_array_equal(x[:, :21], values[key][:, :21])


def test_sequence_requires_distinct_post_touch_flags():
    m = sample()
    m.dev[0, 14] = -155
    a = np.zeros_like(m.c, bool)
    b = a.copy()
    a[0, [14, 16, 17]] = True
    b[0, [15, 24]] = True
    assert select(m, [a, b], 2)[1].tolist() == [16]
    b[0, 15] = False
    assert not select(m, [a, b], 2)[1].size
