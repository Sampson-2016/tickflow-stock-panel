"""仅跟踪人工登记的整笔成交。单进程写入，状态与行情回放隔离。"""

import json
from threading import RLock
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.markets import market_of
from app.services.free_realtime import intraday_vwap as vw
from app.services.free_realtime.vwap_replay import (
    Replay,
    exit_check,
    net_at,
    session_end,
    validate_order,
)


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    action: Literal["open", "close"]
    signal_ms: int = Field(gt=0)
    price: float = Field(gt=0)
    order: Replay | None = None


class SavedCycle(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    active: bool
    day: str
    signal_ms: int
    start: int
    last: int
    side: Literal["buy", "sell"]
    kind: Literal["vwap_z", "vwap_pullback"]
    price: float = Field(gt=0)
    atr: float = Field(gt=0)
    peak: float
    trough: float
    used: int = Field(ge=0)
    reason: str
    order: Replay
    exit: float | None = None
    net: float | None = None
    closed: int | None = None


class CycleBook:
    def __init__(self, root):
        self.path = root / "user_data" / "vwap_cycles.json"
        self.lock = RLock()
        self.records = {}
        self.error = False
        try:
            if self.path.exists():
                records = json.loads(self.path.read_text(encoding="utf-8"))
                self.records = {
                    key: SavedCycle.model_validate(item).model_dump(mode="json", exclude_none=True)
                    for key, item in records.items()
                }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.error = True

    def snapshot(self):
        with self.lock:
            return self.records.copy()

    def _put(self, symbol, item):
        updated = {**self.records, symbol: item}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)
        self.records = updated

    def register(self, sym, req, now, signal=None, bars=()):
        with self.lock:
            if self.error:
                raise ValueError("成交记录读取失败，已暂停登记")
            old = self.records.get(sym, {})
            if req.action == "close":
                if not old.get("active") or req.signal_ms != old["signal_ms"]:
                    raise ValueError("该笔持仓已变化，请刷新")
                net, _ = net_at(
                    sym, Replay(**old["order"]), old["price"], old["side"] == "buy", req.price
                )
                item = {**old, "active": False, "closed": now, "exit": req.price, "net": net}
            else:
                cfg = req.order
                if old.get("active") or not cfg or req.signal_ms <= old.get("closed", 0):
                    raise ValueError("已有未平仓记录或信号已过期")
                if (
                    not signal
                    or signal["symbol"] != sym
                    or signal["ts_ms"] != req.signal_ms
                    or signal.get("source") != "real"
                    or signal["kind"] not in vw.KINDS
                    or signal.get("phase") != "open"
                ):
                    raise ValueError("仅支持真实开仓提示")
                validate_order(sym, cfg)
                if signal["side"] == "sell" and cfg.inventory < cfg.qty:
                    raise ValueError("先卖需有可卖底仓")
                idx = vw.slot(sym, now)
                day = vw.local(sym, now).date()
                if idx is None or now < req.signal_ms or vw.local(sym, req.signal_ms).date() != day:
                    raise ValueError("请在当日交易时段登记")
                w = list(
                    vw.points(
                        sym,
                        [
                            b
                            for b in bars
                            if b["ts_ms"] // vw.MINUTE < now // vw.MINUTE
                            and vw.local(sym, b["ts_ms"]).date() == day
                        ],
                    )
                )
                if (
                    len(w) < 14
                    or w[-1].index != idx - 1
                    or w[-14].index != idx - 14
                    or vw.atr(w) <= 0
                ):
                    raise ValueError("缺少连续分钟行情，无法确定风险距离")
                used = old.get("used", 0) if old.get("day") == str(day) else 0
                if market_of(sym) == "cn" and cfg.asset in ("stock", "etf"):
                    used += cfg.qty
                    if used > cfg.inventory:
                        raise ValueError("当日累计数量超过昨日可卖底仓")
                item = dict(
                    active=True,
                    signal_ms=req.signal_ms,
                    day=str(day),
                    side=signal["side"],
                    price=req.price,
                    order=cfg.model_dump(mode="json"),
                    kind=signal["kind"],
                    start=idx,
                    atr=vw.atr(w),
                    peak=0.0,
                    trough=0.0,
                    used=used,
                    reason="",
                    last=idx - 1,
                )
            self._put(sym, item)
            return item

    def check(self, sym, now, bars):
        idx = vw.slot(sym, now)
        if idx is None:
            return None
        with self.lock:
            old = self.records.get(sym)
            if (
                not old
                or not old["active"]
                or old["day"] != str(vw.local(sym, now).date())
                or old["last"] >= idx - 1
            ):
                return None
            completed = [b for b in bars if b["ts_ms"] // vw.MINUTE < now // vw.MINUTE]
            if (
                not completed
                or vw.target_minute(sym, completed[-1]["ts_ms"], 1) != now // vw.MINUTE
            ):
                return None
            w = list(vw.points(sym, completed))
            if not w or w[-1].ts != completed[-1]["ts_ms"]:
                # 重启后首根尚无增量成交量。只用已结束分钟的价格检查风险、时间和尾盘。
                b = completed[-1]
                w = [vw.Point(b["ts_ms"], b["c"], 0, b["c"], idx - 1)]
            item = {**old, "last": idx - 1}
            cfg = Replay(**item["order"])
            reason = exit_check(sym, cfg, item, w)
            # 已提示后保留待确认状态，仅升级风险或尾盘提醒。
            fire = (
                reason
                and reason != old["reason"]
                and (
                    not old["reason"]
                    or reason == "风险止损"
                    or (idx >= session_end(sym, now) - 5 and old["reason"] != "风险止损")
                )
            )
            if fire:
                item["reason"] = reason
            self._put(sym, item)
            return item if fire else None
