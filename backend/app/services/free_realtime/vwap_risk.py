"""分时风控。金额均以人民币计，交易报价和费用以标的货币计。"""

from datetime import date
from math import ceil, isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.markets import market_of
from app.services.free_realtime import intraday_vwap as vw


class Risk(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    pool: float = Field(default=200000, gt=0, le=1e10)
    order_limit: float = Field(default=50000, gt=0, le=1e10)
    per_trade: float = Field(default=400, gt=0, le=1e9)
    daily: float = Field(default=1000, gt=0, le=1e9)
    consecutive: int = Field(default=3, ge=1, le=100)
    usd: float = Field(default=7.2, gt=0, le=100)
    hkd: float = Field(default=0.92, gt=0, le=100)
    premium: float = Field(default=1, gt=0, le=100)
    filter_iopv: bool = True

    def fx(self, sym):
        return {"cn": 1.0, "us": self.usd, "hk": self.hkd}[market_of(sym)]


class Ledger(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    pnl: float = 0
    streak: int = 0
    halted: str = ""
    cash: float = 0
    reserved: float = 0

    def reason(self, r):
        if self.halted:
            return self.halted
        if self.pnl <= -r.daily:
            return "日亏损熔断"
        return "连续亏损熔断" if self.streak >= r.consecutive else ""

    def settle(self, net, r):
        self.pnl += net
        self.streak = self.streak + 1 if net < 0 else 0
        self.halted = self.reason(r)


class Plan(BaseModel):
    qty: int = 0
    cash: float = 0
    loss: float = 0
    stop: float = 0
    reason: str = ""
    premium: float | None = None


class Replay(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    trade_mode: Literal["base", "day"] | None = None
    risk: Risk = Field(default_factory=Risk)
    cross_border: bool = False
    gated: bool = True
    mode: Literal["managed", "fixed", "legacy"] = "managed"
    strategy: Literal["both", "vwap_z", "vwap_pullback"] = "both"
    asset: Literal["stock", "etf", "etf_t0", "bond"] = "stock"
    qty: int = Field(gt=0, le=10_000_000)
    inventory: int = Field(ge=0, le=100_000_000)
    hold: int = Field(default=15, ge=1, le=60)
    days: int = Field(default=5, ge=1, le=30)
    end: date | None = None
    slippage: float = Field(default=2, ge=0, le=100)
    lot: int = Field(default=100, ge=1, le=100000)
    all_in: bool = False
    etf_limit: Literal[10, 20] = 10


def fee(symbol, cfg, value, sell):
    """单边金额。佣金无最低额；按成本提示叠加规费，支持全佣口径。"""
    if symbol.endswith(".US"):
        return 1.0
    if symbol.endswith(".HK"):
        stamp = ceil(round(value * 0.001, 8)) if cfg.asset == "stock" else 0
        return value * 0.000177 + 0.5 + stamp
    if cfg.asset != "stock":
        return value * (
            (0.00005 if cfg.asset == "bond" else 0.000045) + (0 if cfg.all_in else 0.00004)
        )
    bj = symbol.endswith(".BJ")
    commission = 0.00005 if bj else 0.00008
    transfer = 0 if symbol.endswith(".SZ") else 0.00001
    regulatory = 0 if cfg.all_in else (0.000145 if bj else 0.0000541)
    return value * (commission + transfer + regulatory + (0.0005 if sell else 0))


def validate_order(symbol, cfg):
    market = market_of(symbol)
    if (market == "us" and cfg.asset != "stock") or (
        market == "hk" and cfg.asset not in ("stock", "etf")
    ):
        raise ValueError("资产类型与市场不匹配")
    lot = 1 if market == "us" else cfg.lot if market == "hk" else 10 if cfg.asset == "bond" else 100
    if cfg.qty % lot:
        raise ValueError(f"每笔数量必须是 {lot} 的整数倍")
    if cfg.trade_mode == "day" and market == "cn" and cfg.asset not in ("etf_t0", "bond"):
        raise ValueError("该品种 T+1，空仓日内不可用，请改用底仓做 T")
    if cfg.trade_mode == "base" and cfg.inventory < cfg.qty:
        raise ValueError("底仓做 T 需至少一笔日初可卖数量")
    if cfg.trade_mode == "day" and cfg.inventory:
        raise ValueError("空仓日内模式底仓必须为零")
    if market == "cn" and cfg.asset in ("stock", "etf") and cfg.inventory < cfg.qty:
        raise ValueError("T+1 品种需至少一笔可卖底仓")


def premium_check(price, ref, ts, risk):
    if not ref or not 0 <= ts - ref["ts_ms"] <= 60000 or ref.get("received", ref["ts_ms"]) > ts:
        return None, "缺少有效 IOPV"
    value = ref["value"]
    if not isfinite(value) or value <= 0:
        return None, "无效 IOPV"
    pct = (price / value - 1) * 100
    return pct, "折溢价超限" if abs(pct) > risk.premium + 1e-9 else ""


def plan(sym, cfg, r, account, price, atr, side, mode, *, ts=0, ref=None, limit=10_000_000):
    market = market_of(sym)
    buy = side == "buy"
    reason = account.reason(r)
    if reason:
        return Plan(reason=reason)
    if mode == "day" and not buy:
        return Plan(reason="空仓仅先买")
    if mode == "day" and market == "cn" and cfg.asset not in ("etf_t0", "bond"):
        return Plan(reason="T+1 不可日内清仓")
    if not isfinite(atr) or atr <= 0 or not isfinite(price) or price <= 0:
        return Plan(reason="缺少有效波动或价格")
    pct = None
    if r.filter_iopv and (cfg.cross_border or cfg.asset == "etf_t0" or sym == "513310.SH"):
        pct, reason = premium_check(price, ref, ts, r)
        if reason:
            return Plan(reason=reason, premium=pct)
    lot = 1 if market == "us" else cfg.lot if market == "hk" else 10 if cfg.asset == "bond" else 100
    if mode == "base":
        limit = min(limit, cfg.inventory)
    fx = r.fx(sym)
    budget = min(r.order_limit, r.pool - account.cash)
    risk = min(r.per_trade, r.daily + min(0, account.pnl) - account.reserved)
    distance = vw.PROFILES[market].stop * atr
    stop = price + (-distance if buy else distance)
    if stop <= 0:
        return Plan(reason="风险距离过大")
    # 同时满足整手、含费现金及止损预算。港股印花税向上取整，美股手续费固定。
    low, high = 0, limit // lot
    best = Plan(reason="资金、风险或底仓不足一手")
    while low < high:
        mid = (low + high + 1) // 2
        qty = mid * lot
        cost = fee(sym, cfg, qty * price, not buy)
        slip = (price + stop) * cfg.slippage / 10000
        cash = (qty * max(price, stop) * (1 + cfg.slippage / 10000) + cost) * fx
        loss = (qty * (distance + slip) + cost + fee(sym, cfg, qty * stop, buy)) * fx
        if cash <= budget and loss <= risk:
            best = Plan(qty=qty, cash=cash, loss=loss, stop=stop, premium=pct)
            low = mid
        else:
            high = mid - 1
    return best
