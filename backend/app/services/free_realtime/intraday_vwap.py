"""分时决策。仅用常规交易时段的已收盘快照分钟，时间按交易所当地计算。"""

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from statistics import fmean, pstdev

from app.markets import CN_TZ, US_TZ, get_market, market_of

MINUTE = 60_000
KINDS = ("vwap_z", "vwap_pullback")


def local(symbol, ms):
    return datetime.fromtimestamp(
        ms / 1000, US_TZ if symbol and market_of(symbol) == "us" else CN_TZ
    )


def sessions(symbol):
    market = market_of(symbol)
    if market == "us":
        return ((570, 960),)
    return tuple(
        (a.hour * 60 + a.minute, b.hour * 60 + b.minute) for a, b in get_market(market).sessions
    )


def slot(symbol, ms):
    dt = local(symbol, ms)
    m = dt.hour * 60 + dt.minute
    offset = 0
    for start, end in sessions(symbol):
        if start <= m < end:
            return offset + m - start
        offset += end - start
    return None


def target_minute(symbol, ms, offset):
    """交易分钟序号映射回绝对分钟。尾盘不跨日取样。"""
    dt = local(symbol, ms)
    minute = dt.hour * 60 + dt.minute
    index = slot(symbol, ms)
    if index is None:
        return None
    remaining = index + offset
    for start, end in sessions(symbol):
        if remaining < end - start:
            return ms // MINUTE + start + remaining - minute
        remaining -= end - start
    return None


@dataclass(frozen=True)
class Point:
    ts: int
    price: float
    volume: float
    vwap: float
    index: int


@dataclass(frozen=True)
class Decision:
    kind: str
    side: str
    z: float
    er: float
    rvol: float


def points(symbol, bars):
    """用相邻分钟末累计量差，排除下一分钟首笔。断档后重新预热。"""
    prev = None
    weighted = total = 0.0
    last_day = None
    for b in bars:
        ts = b["ts_ms"]
        idx = slot(symbol, ts)
        if idx is None:
            continue
        day = local(symbol, ts).date()
        vol = b.get("volume")
        price = b["c"]
        if (
            day != last_day
            or vol is None
            or not isfinite(vol)
            or vol < 0
            or not isfinite(price)
            or price <= 0
        ):
            prev = None
        last_day = day
        if prev is None or prev[0] + 1 != idx or vol < prev[1]:
            weighted = total = 0.0
        else:
            delta = vol - prev[1]
            weighted += price * delta
            total += delta
            if total:
                yield Point(ts, price, delta, weighted / total, idx)
        prev = (idx, vol) if vol is not None and isfinite(vol) and vol >= 0 else None


def decide(window):
    """21 个连续观测，前 20 根确定偏离尺度，末根确认。RVOL 相对前 20 分钟。"""
    if len(window) < 21:
        return None
    w = window[-21:]
    last = w[-1]
    if last.index - w[0].index != 20 or last.volume <= 0:
        return None
    dist = [p.price - p.vwap for p in w]
    sigma = pstdev(dist[:-1])
    avg = fmean(p.volume for p in w[:-1])
    if sigma <= 0 or avg <= 0:
        return None
    z0, z = dist[-2] / sigma, dist[-1] / sigma
    rvol = last.volume / avg
    # 以回踩之前的 15 分钟判定趋势，避免回踩本身抹去趋势。
    path = sum(abs(a.price - b.price) for a, b in zip(w[-18:-3], w[-17:-2], strict=True))
    move = w[-3].price - w[-18].price
    er = abs(move) / path if path else 0.0
    change = last.price - w[-2].price
    for sign, side in ((1, "buy"), (-1, "sell")):
        if change * sign <= 0:
            continue
        if er <= 0.30 and sign * z0 <= -2 and -1.5 <= sign * z < 0 and rvol >= 0.5:
            return Decision(KINDS[0], side, z, er, rvol)
        if (
            er >= 0.55
            and move * sign > 0
            and (w[-3].vwap - w[-18].vwap) * sign > 0
            and sum(x * sign > 0 for x in dist[-18:-2]) >= 12
            and dist[-3] * sign > dist[-2] * sign
            and abs(z0) <= 0.8
            and z * sign > 0
            and w[-2].volume < avg
            and rvol >= 1
        ):
            return Decision(KINDS[1], side, z, er, rvol)
    return None
