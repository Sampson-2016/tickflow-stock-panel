"""分时决策。仅用常规交易时段的已收盘快照分钟，时间按交易所当地计算。"""

import itertools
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


# HKEX CT/075/25 与 NYSE 2026 证券市场提前收市表。
SHORT = {"hk": {"2026-02-16", "2026-12-24", "2026-12-31"}, "us": {"2026-11-27", "2026-12-24"}}


def sessions(symbol, day=None):
    market = market_of(symbol)
    if day and str(day) in SHORT.get(market, ()):
        return ((570, 780 if market == "us" else 720),)
    if market == "us":
        return ((570, 960),)
    return tuple(
        (a.hour * 60 + a.minute, b.hour * 60 + b.minute) for a, b in get_market(market).sessions
    )


def slot(symbol, ms):
    dt = local(symbol, ms)
    m = dt.hour * 60 + dt.minute
    offset = 0
    for start, end in sessions(symbol, dt.date()):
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
    for start, end in sessions(symbol, dt.date()):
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
    tr: float = 0.0


@dataclass(frozen=True)
class Decision:
    kind: str
    side: str
    z: float
    er: float
    rvol: float
    evidence: tuple[str, ...] = ()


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
                high, low = b.get("h") or price, b.get("l") or price
                yield Point(
                    ts, price, delta, weighted / total, idx, max(high, prev[2]) - min(low, prev[2])
                )
        prev = (
            (idx, vol, price)
            if isfinite(price) and price > 0 and vol is not None and isfinite(vol) and vol >= 0
            else None
        )


@dataclass(frozen=True)
class Profile:
    er: float
    fraction: float
    tolerance: float
    wait: int
    volume: float
    deviation: float
    target: float
    minimum: float
    trail: float
    stop: float
    timeout: int


PROFILES = {
    "cn": Profile(0.40, 0.65, 0.5, 3, 0.8, 1.8, 0.4, 0.2, 0.40, 1.5, 45),
    "hk": Profile(0.42, 0.65, 0.6, 3, 0.9, 2, 0.4, 0.3, 0.55, 1.8, 45),
    "us": Profile(0.45, 0.70, 0.6, 4, 0.9, 2, 0.5, 0.2, 0.45, 1.8, 60),
}


def atr(w):
    return fmean(p.tr for p in w[-14:])


def evidence(w, sign):
    """回踩/极值当分钟的辅助确认，不单独发信号。"""
    prices = [p.price for p in w]
    changes = [b - a for a, b in zip(prices[-15:-1], prices[-14:], strict=True)]
    path = sum(map(abs, changes))
    tags = []
    if path and sign * sum(changes) / path <= -0.4:
        tags.append("RSI极值")
    scale = pstdev(prices)
    if scale and sign * (prices[-1] - fmean(prices)) <= -2 * scale:
        tags.append("布林越界")
    prev = min(w[-6:-1], key=lambda p: sign * p.price)
    if sign * (prices[-1] - prev.price) < 0 and w[-1].volume < prev.volume:
        tags.append("量价背离")
    return tuple(tags)


def pullback(window, profile, sign):
    for delay in range(1, profile.wait + 1):
        before = window[:-delay]
        if len(before) < 20 or window[-1].index - before[-20].index != 19 + delay:
            break
        touch = before[-1]
        trend = before[-17:-1]
        move = sign * (trend[-1].price - trend[0].price)
        path = sum(abs(a.price - b.price) for a, b in itertools.pairwise(trend))
        if not path or move < profile.er * path or sign * (trend[-1].vwap - trend[0].vwap) <= 0:
            continue
        if sum(sign * (p.price - p.vwap) > 0 for p in trend) < 16 * profile.fraction:
            continue
        if sign * (touch.price - trend[-1].price) >= 0 or touch.volume <= 0:
            continue
        if any(sign * (p.price - touch.price) > 0 for p in window[-delay:-1]):
            continue  # 只在首次收复回踩价时触发
        if sign * (window[-1].price - touch.price) <= 0:
            continue
        ema = before[-20].price
        for p in before[-19:]:
            ema += (p.price - ema) * 2 / 9
        vol = sum(p.volume for p in before[-15:])
        local_avg = sum(p.price * p.volume for p in before[-15:]) / vol
        if min(abs(touch.price - m) for m in (ema, local_avg)) <= profile.tolerance * atr(before):
            return move / path, evidence(before[-20:], sign)
    return None


def decide(window, market="cn", *, legacy=False):
    """21 个连续观测，前 20 根确定偏离尺度，末根确认。RVOL 相对前 20 分钟。"""
    if len(window) < 21:
        return None
    profile = PROFILES[market]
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
        if (
            er <= 0.30
            and sign * z0 <= -(2 if legacy else profile.deviation)
            and -1.5 <= sign * z < 0
            and rvol >= 0.5
        ):
            return Decision(KINDS[0], side, z, er, rvol, () if legacy else evidence(w[:-1], sign))
        if not legacy:
            if z * sign > 0 and rvol >= profile.volume:
                hit = pullback(window, profile, sign)
                if hit:
                    return Decision(KINDS[1], side, z, hit[0], rvol, hit[1])
            continue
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
