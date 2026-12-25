"""Read-only 1m Parquet adapter. Labelled by minute end, Asia/Shanghai."""

from pathlib import Path

import numpy as np
import polars as pl

from app.services.free_realtime import intraday_vwap as vw

HERE = Path(__file__).parent
CLOCK = np.r_[571:691, 781:901]


def universe():
    result = {}
    for line in (HERE / "universe.txt").read_text(encoding="utf8").splitlines():
        sector, *items = line.split()
        for item in items:
            code = item[:6]
            key = code + (".SH" if code.startswith(("5", "6")) else ".SZ")
            if key in result:
                raise ValueError(key)
            result[key] = (
                sector,
                item[6:],
                "ETF" if sector == "ETF" else f"G{len(result) % 10 + 1:02}",
            )
    return result


def source(root, symbol):
    kind = "etf" if universe()[symbol][0] == "ETF" else "stock"
    code, ex = symbol.split(".")
    return root / kind / "data" / f"{kind}_1m" / ex / f"{code}.parquet"


def load(root, symbol):
    path = source(root, symbol)
    code, ex = symbol.split(".")
    raw = pl.read_parquet(path)
    t = raw["timestamp"]
    if t.dtype.time_zone or not t.is_sorted() or t.n_unique() != len(t) or t.null_count():
        raise ValueError(f"{symbol} 时间戳必须唯一、有序、UTC+8 本地无时区")
    if raw["exchange"].unique().to_list() != [ex] or raw["symbol"].unique().to_list() != [code]:
        raise ValueError(symbol)
    days, di = np.unique(t.dt.date().to_numpy(), return_inverse=True)
    minute = t.dt.hour().to_numpy().astype(int) * 60 + t.dt.minute().to_numpy()
    slot = np.searchsorted(CLOCK, minute)
    ok = (slot < 240) & (CLOCK[slot.clip(max=239)] == minute)
    if not np.all(ok | (minute == 570)):
        raise ValueError(f"{symbol} 非预期分钟标签")
    fields = []
    for col in ("open", "high", "low", "close", "volume", "turnover"):
        data = np.full((len(days), 240), np.nan)
        data[di[ok], slot[ok]] = raw[col].to_numpy()[ok]
        fields.append(data)
    o, h, low, c, v, a = fields
    valid = (
        np.isfinite(o + h + low + c + v + a)
        & (low > 0)
        & (v >= 0)
        & (a >= 0)
        & (low <= np.minimum(o, c) + 1e-6)
        & (h >= np.maximum(o, c) - 1e-6)
    )
    ratio = np.divide(a, v, out=np.zeros_like(a), where=v > 0)
    unit = np.nanmedian((ratio / c)[valid & (v > 0)])
    if not 0.98 < unit < 1.02:
        raise ValueError(f"{symbol} 成交量金额单位异常 {unit}")
    quality = dict(
        rows=len(raw),
        days=len(days),
        bad=int((~valid).sum()),
        zero=int((v == 0).sum()),
        outside=int((valid & (v > 0) & ((ratio < low - 0.002) | (ratio > h + 0.002))).sum()),
        short=int((~valid.all(axis=1)).sum()),
        unit=float(unit),
    )
    return days, fields, valid, quality


def screen(c, v, avg):
    """Necessary conditions only. Recheck each survivor with the production decision."""

    def lag(x, n):
        return np.roll(x, n, axis=1)

    def rolling(x, n):
        total = np.cumsum(x, axis=1, dtype=float)
        return total - lag(total, n)

    p = vw.PROFILES["cn"]
    d = c - avg
    change = c - lag(c, 1)
    path = rolling(abs(change), 15)
    move = c - lag(c, 15)
    rv = v * 20
    mean = lag(rolling(v, 20), 1)
    prior = lag(d, 1)
    var = lag(rolling(d * d, 20) / 20 - (rolling(d, 20) / 20) ** 2, 1)
    regression = (
        (change * d < 0)
        & (prior * d > 0)
        & (rv >= 0.5 * mean)
        & (abs(lag(move, 2)) <= 0.30 * lag(path, 2) + 1e-8)
        & (prior**2 >= p.deviation**2 * var - 1e-7)
        & (d * d <= 2.25 * var + 1e-7)
    )
    trend = np.zeros_like(c, dtype=bool)
    for k in range(1, p.wait + 1):
        m = lag(move, k + 1)
        trend |= (
            (m * change > 0)
            & (m * lag(change, k) < 0)
            & (abs(m) + 1e-8 >= p.er * lag(path, k + 1))
            & ((c - lag(c, k)) * change > 0)
        )
    possible = (v > 0) & (regression | (trend & (rv >= p.volume * mean) & (change * d > 0)))
    possible[:, :20] = False
    return possible


def indicators(fields, valid):
    _open, h, low, c, v, _ = fields
    # A gap ends the tradable prefix. Never discard earlier trades because of a later gap.
    length = np.cumprod(valid, axis=1).sum(axis=1)
    vol = np.nan_to_num(v)
    vol[:, 0] = 0  # P0 uses first regular minute as cumulative-volume baseline.
    total = vol.cumsum(axis=1)
    avg = np.divide(np.nancumsum(c * vol, axis=1), total, out=np.zeros_like(c), where=total > 0)
    prev = np.roll(c, 1, axis=1)
    tr = np.maximum(prev, h) - np.minimum(prev, low)
    flags = screen(c, vol, avg)
    j = np.arange(240)[None, :]
    flags &= (j >= np.argmax(total > 0, axis=1)[:, None] + 20) & (j < length[:, None]) & (j < 229)
    return length, avg, tr, flags


def candidates(c, v, avg, tr, flags):
    """Refine the necessary trend conditions before constructing Python Points."""
    i, j = np.nonzero(flags)
    p = vw.PROFILES["cn"]
    sign = np.sign(c[i, j] - c[i, j - 1])
    keep = sign * (c[i, j] - avg[i, j]) < 0
    for delay in range(1, p.wait + 1):
        k = j - delay
        touch = c[i, k]
        # Local anchors use only minutes up to and including the pullback.
        ema = c[i, k - 19].copy()
        for offset in range(18, -1, -1):
            ema += (c[i, k - offset] - ema) * 2 / 9
        vol = weighted = ranges = 0
        for offset in range(15):
            vol = vol + v[i, k - offset]
            weighted = weighted + v[i, k - offset] * c[i, k - offset]
            if offset < 14:
                ranges = ranges + tr[i, k - offset]
        local = weighted / np.maximum(vol, 1)
        keep |= (
            (k >= 20)
            & (sign * (touch - c[i, k - 1]) < 0)
            & (sign * (c[i, j] - touch) > 0)
            & (np.minimum(abs(touch - ema), abs(touch - local)) <= p.tolerance * ranges / 14 + 1e-8)
        )
    return i[keep], j[keep]
