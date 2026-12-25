"""按实际接收时间记录 IOPV。与行情分开存储，避免改变旧快照的 schema。"""

import json
import re
from bisect import bisect_right
from math import isfinite
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field

from app.services.free_realtime import intraday_vwap as vw


class Reference(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")
    value: float = Field(gt=0)
    ts_ms: int = Field(gt=0)


class References:
    def __init__(self, root):
        self.root = root / "user_data" / "intraday_iopv"
        self.latest = {}
        self.quotes = {}
        self.lock = Lock()

    def path(self, sym, day):
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}\.(SH|SZ|BJ|US|HK)", sym):
            raise ValueError("无效标的")
        return self.root / f"{sym}-{day.isoformat()}.jsonl"

    def add(self, sym, ref, now):
        if not 0 <= now - ref.ts_ms <= 60000 or vw.slot(sym, ref.ts_ms) is None:
            raise ValueError("仅接受交易时段内最近 60 秒的参考净值")
        path = self.path(sym, vw.local(sym, now).date())
        row = {**ref.model_dump(), "received": now}
        with self.lock:
            old = self.latest.get(sym)
            if old and old["ts_ms"] >= ref.ts_ms:
                raise ValueError("参考净值时间未更新")
            self.root.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
            self.latest[sym] = row
        return row

    def observe(self, quotes, now):
        with self.lock:
            for sym in self.latest.keys() & quotes.keys():
                price = quotes[sym].get("now") or quotes[sym].get("price")
                if isinstance(price, (float, int)) and isfinite(price) and price > 0:
                    self.quotes[sym] = (price, now)

    def snapshot(self, now):
        with self.lock:
            result = {}
            for sym, ref in self.latest.items():
                if not 0 <= now - ref["ts_ms"] <= 60000:
                    continue
                price, stamp = self.quotes.get(sym, (0, 0))
                pct = (
                    (price / ref["value"] - 1) * 100
                    if 0 <= now - stamp <= 60000 and stamp >= ref["received"]
                    else None
                )
                result[sym] = {**ref, "pct": pct}
            return result

    def get(self, sym):
        with self.lock:
            return self.latest.get(sym)

    def history(self, sym, day, bars):
        path = self.path(sym, day)
        if not path.exists():
            return
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                ref = Reference(value=item["value"], ts_ms=item["ts_ms"])
                rows.append({**ref.model_dump(), "received": int(item["received"])})
            except (KeyError, TypeError, ValueError):
                continue
        rows.sort(key=lambda row: row["received"])
        times = [r["received"] for r in rows]
        for b in bars.values():
            i = bisect_right(times, b["first_ts"])
            if i:
                b["ref"] = rows[i - 1]
