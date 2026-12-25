"""Fixed offline ablations. All distances are in price units per share."""

from itertools import pairwise

from app.services.free_realtime import intraday_vwap as vw
from app.services.free_realtime.vwap_risk import fee

EXPERIMENTS = ("both", "regime", "cost", "exit", "frequency", "combined")
LABELS = dict(
    zip(EXPERIMENTS, ("双策略", "行情过滤", "成本过滤", "止盈止损", "降频", "组合"), strict=True)
)


def reject(b, i, d, atr, mode, entered):
    if mode in ("frequency", "combined") and (i < 60 or entered):
        return "frequency"
    sign = 1 if d.side == "buy" else -1
    px = b.o[i]
    if mode in ("regime", "combined"):
        prices = b.c[i - 21 : i]
        if max(b.tr[i - 3 : i]) > 3 * atr or abs(px - prices[-1]) > 2 * atr:
            return "shock"
        move = prices[-1] - prices[0]
        path = sum(abs(x - y) for x, y in pairwise(prices))
        if not path:
            return "flat"
        if d.kind == "vwap_z":
            if abs(move) > 0.25 * path:
                return "not_range"
        elif sign * move < 0.35 * path or sign * (b.avg[i - 1] - b.avg[i - 11]) <= 0:
            return "not_trend"
    if mode in ("cost", "combined"):
        room = sign * (b.avg[i - 1] - px) if d.kind == "vwap_z" else 3 * atr
        friction = (
            fee(b.sym, b.cfg, px, True)
            + fee(b.sym, b.cfg, px, False)
            + 2 * b.cfg.slippage * px / 10000
        )
        if room < 2 * friction:
            return "cost"
    return None


def risk_atr(atr):
    return atr * 2.25 / vw.PROFILES["cn"].stop


def adaptive_exit(pos, p, net):
    sign = 1 if pos["side"] == "buy" else -1
    move = sign * (p.price - pos["price"])
    atr = pos["atr"]
    pos["best"] = max(pos.get("best", 0), move)
    if move <= -2.25 * atr:
        return "风险止损"
    if p.index >= 234:
        return "尾盘退出"
    if net > 0 and move >= 3 * atr:
        return "波动止盈"
    if pos["best"] >= 2 * atr and move <= pos["best"] - atr:
        return "移动退出"
    if p.index + 1 - pos["start"] >= 45:
        return "时间退出"
    return None
