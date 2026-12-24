"""Tests for 盘中分时历史补全 (backfill) 与多股同列组合后端持久化。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.data_providers.free_realtime.schemas import (
    FREE_REALTIME_COLUMNS,
    FREE_REALTIME_SCHEMA,
)
from app.markets import CN_TZ
from app.services.free_realtime import backfill
from app.services.free_realtime.store import RealtimeStore


def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _live_row(symbol: str, ts_ms: int, trade_date: date, **over) -> dict:
    row = {
        "symbol": symbol,
        "name": "测试标的",
        "asset_type": "stock",
        "last_price": 10.5,
        "open": 10.0,
        "prev_close": 9.8,
        "high": 10.6,
        "low": 9.9,
        "change_pct": (10.5 / 9.8 - 1.0),
        "volume": 1_000_000.0,
        "amount": 10_400_000.0,
        "bid1_price": None,
        "ask1_price": None,
        "bid1_volume": None,
        "ask1_volume": None,
        "source": "sina",
        "ts_ms": ts_ms,
        "trade_date": trade_date,
    }
    row.update(over)
    return row


def _live_df(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)


@pytest.fixture(autouse=True)
def _clear_backfill_state():
    backfill._attempts.clear()
    backfill._inflight.clear()
    yield
    backfill._attempts.clear()
    backfill._inflight.clear()


class TestBackfill:
    def _freeze(self, monkeypatch, day: date, now: datetime):
        monkeypatch.setattr(backfill, "current_trade_date", lambda sym=None: day)

        class _FakeTime:
            @staticmethod
            def time() -> float:
                return now.timestamp()

        monkeypatch.setattr(backfill, "time", _FakeTime)

    def test_ashare_prefix_backfill_and_dedup(self, tmp_path, monkeypatch):
        day = date(2026, 12, 24)
        now = datetime(2026, 12, 24, 10, 35, 0, tzinfo=CN_TZ)
        self._freeze(monkeypatch, day, now)
        sym = "513310.SH"
        earliest = _epoch_ms(datetime(2026, 12, 24, 10, 30, 5, tzinfo=CN_TZ))
        store = RealtimeStore(tmp_path)
        store.append(_live_df([_live_row(sym, earliest, day)]))

        calls = []

        def fake_fetch(symbol, date_str, use_cache=True):
            calls.append((symbol, date_str, use_cache))
            return {
                "date": date_str,
                "pre_close": 9.99,  # 存储已有 prev_close 应优先
                "source": "tencent",
                "bars": [
                    {"m": 570, "o": 10.0, "c": 10.05, "h": 10.06, "l": 9.99, "v": 100.0, "amt": 100_500.0},
                    {"m": 571, "o": 10.05, "c": 10.10, "h": 10.12, "l": 10.04, "v": 200.0, "amt": 202_000.0},
                    # 结束于 10:30:00 <= 最早实时 tick(10:30:05) → 补入
                    {"m": 630, "o": 10.10, "c": 10.40, "h": 10.45, "l": 10.10, "v": 300.0, "amt": 313_500.0},
                    # 结束于 10:31:00 > 最早 tick → 不补 (该分钟由实时数据覆盖)
                    {"m": 631, "o": 10.40, "c": 10.50, "h": 10.50, "l": 10.40, "v": 999.0, "amt": 1_048_000.0},
                    # 未来分钟 → 丢弃
                    {"m": 700, "o": 10.5, "c": 10.6, "h": 10.6, "l": 10.5, "v": 1.0, "amt": 10.0},
                ],
            }

        monkeypatch.setattr(backfill.replay, "fetch_minute_bars", fake_fetch)
        res = backfill.ensure_intraday_history(sym, day, store=store)
        assert res == {"status": "ok", "added": 3}
        assert calls and calls[0][2] is False  # 禁用 replay 缓存, 避免盘中半日缓存

        df = store.list_day(sym, day)
        assert df.height == 4
        rows = df.to_dicts()
        assert [r["source"] for r in rows] == ["backfill", "backfill", "backfill", "sina"]
        # 时间戳尾对齐 & 严格早于最早实时 tick
        assert rows[0]["ts_ms"] == _epoch_ms(datetime(2026, 12, 24, 9, 30, tzinfo=CN_TZ))
        assert rows[1]["ts_ms"] == _epoch_ms(datetime(2026, 12, 24, 9, 31, tzinfo=CN_TZ))
        assert rows[2]["ts_ms"] == _epoch_ms(datetime(2026, 12, 24, 10, 30, tzinfo=CN_TZ))
        assert rows[3]["ts_ms"] == earliest
        # 累计量/额逐分钟累加
        assert rows[0]["volume"] == 100.0 and rows[0]["amount"] == 100_500.0
        assert rows[1]["volume"] == 300.0 and rows[1]["amount"] == pytest.approx(302_500.0)
        assert rows[2]["volume"] == 600.0 and rows[2]["amount"] == pytest.approx(616_000.0)
        # 日内高低价累计; 昨收取存储已有行; 名称/类型继承已有行
        assert rows[0]["open"] == 10.0
        assert rows[2]["high"] == pytest.approx(10.45)
        assert rows[2]["low"] == 9.99
        assert rows[2]["prev_close"] == 9.8
        assert rows[2]["change_pct"] == pytest.approx(10.4 / 9.8 - 1.0)
        assert rows[2]["name"] == "测试标的"
        # 已有实时行未被覆盖
        assert rows[3]["last_price"] == 10.5 and rows[3]["volume"] == 1_000_000.0

        # 冷却期内重复请求直接跳过, 不重复拉取/落盘
        res2 = backfill.ensure_intraday_history(sym, day, store=store)
        assert res2["status"] == "cooldown"
        assert store.list_day(sym, day).height == 4

    def test_skip_when_data_starts_at_open(self, tmp_path, monkeypatch):
        day = date(2026, 12, 24)
        now = datetime(2026, 12, 24, 10, 35, 0, tzinfo=CN_TZ)
        self._freeze(monkeypatch, day, now)
        sym = "600519.SH"
        store = RealtimeStore(tmp_path)
        # 09:31 已在跟 → 无需补全, 也不应访问外部源
        store.append(_live_df([
            _live_row(sym, _epoch_ms(datetime(2026, 12, 24, 9, 31, 0, tzinfo=CN_TZ)), day)
        ]))

        def boom(*args, **kwargs):
            raise AssertionError("开盘就在跟的标的不应触发外部分钟源")

        monkeypatch.setattr(backfill.replay, "fetch_minute_bars", boom)
        res = backfill.ensure_intraday_history(sym, day, store=store)
        assert res == {"status": "skipped", "added": 0}

    def test_existing_empty_fills_whole_day_up_to_now(self, tmp_path, monkeypatch):
        day = date(2026, 12, 24)
        now = datetime(2026, 12, 24, 10, 4, 0, tzinfo=CN_TZ)
        self._freeze(monkeypatch, day, now)
        sym = "000158.SZ"
        store = RealtimeStore(tmp_path)

        def fake_fetch(symbol, date_str, use_cache=True):
            return {
                "date": date_str,
                "pre_close": 10.0,
                "source": "tencent",
                "bars": [
                    {"m": 570, "o": 10.1, "c": 10.2, "h": 10.2, "l": 10.1, "v": 50.0, "amt": 50_500.0},
                    {"m": 571, "o": 10.2, "c": 10.3, "h": 10.3, "l": 10.2, "v": 50.0, "amt": 51_000.0},
                    {"m": 602, "o": 10.3, "c": 10.4, "h": 10.4, "l": 10.3, "v": 50.0, "amt": 51_500.0},
                    {"m": 603, "o": 10.4, "c": 10.5, "h": 10.5, "l": 10.4, "v": 50.0, "amt": 52_000.0},
                ],
            }

        monkeypatch.setattr(backfill.replay, "fetch_minute_bars", fake_fetch)
        res = backfill.ensure_intraday_history(sym, day, store=store)
        assert res == {"status": "ok", "added": 4}
        df = store.list_day(sym, day)
        assert df.height == 4
        assert df["last_price"].to_list()[-1] == 10.5

    def test_historical_date_is_not_backfilled(self, tmp_path):
        store = RealtimeStore(tmp_path)
        res = backfill.ensure_intraday_history("513310.SH", date(2020, 1, 2), store=store)
        assert res == {"status": "skipped", "added": 0}

    def test_us_bar_time_is_et_0400_aligned(self):
        ms = backfill._bar_end_ms("NVDA.US", "2026-12-24", 1)
        expected = _epoch_ms(
            datetime(2026, 12, 24, 4, 1, tzinfo=backfill.replay.US_TZ)
        )
        assert ms == expected
        # 美股 m=81 → 05:21 ET (北京 18:21 冬令时)
        assert backfill._bar_end_ms("NVDA.US", "2026-12-24", 81) - ms == 80 * 60_000

    def test_merge_history_keeps_existing_rows_on_same_ts(self, tmp_path):
        store = RealtimeStore(tmp_path)
        day = date(2026, 12, 24)
        ts = _epoch_ms(datetime(2026, 12, 24, 9, 30, tzinfo=CN_TZ))
        store.append(_live_df([_live_row("513310.SH", ts, day, last_price=10.5)]))
        hist = _live_df([
            _live_row("513310.SH", ts, day, last_price=1.0, source="backfill"),
            _live_row("513310.SH", ts - 60_000, day, last_price=2.0, source="backfill"),
        ])
        added = store.merge_history(hist)
        assert added == 1
        df = store.list_day("513310.SH", day)
        assert df.height == 2
        first = df.row(0, named=True)
        kept = df.row(1, named=True)
        assert first["last_price"] == 2.0 and first["source"] == "backfill"
        assert kept["last_price"] == 10.5 and kept["source"] == "sina"


class TestGridPresetStore:
    def test_roundtrip_and_sanitize(self, tmp_path):
        from app.custom.easyquotation_t_signal import GridPresetStore

        store = GridPresetStore(tmp_path)
        assert store.get_state()["presets"] == []
        saved = store.put_state({
            "presets": [
                {
                    "id": "p_us",
                    "name": "  美股  ",
                    "cols": 9,
                    "rows": 0,
                    "pinned": ["nvda.us", " tan.us", "", 123],
                    "order": ["nvda.us", "tan.us"],
                    "updatedAt": 1735000000000,
                },
                {"id": "p_us", "name": "重复 id 丢弃", "cols": 2, "rows": 2},
                {"id": "", "name": "空 id 丢弃"},
                {"id": "p_ah", "name": "AH股", "cols": 3, "rows": 2, "pinned": [], "order": []},
                "garbage",
            ],
            "active_id": "p_us",
        })
        assert [p["id"] for p in saved["presets"]] == ["p_us", "p_ah"]
        us = saved["presets"][0]
        assert us["name"] == "美股"
        assert us["cols"] == 5 and us["rows"] == 1  # 夹在 1..5
        assert us["pinned"] == ["NVDA.US", "TAN.US"]
        assert us["updatedAt"] == 1735000000000
        assert saved["active_id"] == "p_us"

        # 重新读取 (新实例) 得到一致数据
        reloaded = GridPresetStore(tmp_path).get_state()
        assert [p["id"] for p in reloaded["presets"]] == ["p_us", "p_ah"]
        assert reloaded["active_id"] == "p_us"
        raw = json.loads((tmp_path / "user_data" / "grid_presets.json").read_text(encoding="utf-8"))
        assert raw["active_id"] == "p_us"

    def test_invalid_active_id_and_max_limit(self, tmp_path):
        from app.custom.easyquotation_t_signal import GridPresetStore

        store = GridPresetStore(tmp_path)
        presets = [
            {"id": f"p{i}", "name": f"组合{i}", "cols": 2, "rows": 2}
            for i in range(25)
        ]
        state = store.put_state({"presets": presets, "active_id": "not-exist"})
        assert len(state["presets"]) == 20
        assert state["active_id"] is None
        with pytest.raises(ValueError):
            store.put_state({"presets": "not-a-list"})
        with pytest.raises(ValueError):
            store.put_state("not-a-dict")  # type: ignore[arg-type]


class TestTencentUsMinuteReplay:
    """腾讯美股分钟分时 (usMinute) 解析与本地实时落盘合并。"""

    PAYLOAD = {
        "date": "2026-12-24",
        "qt": ["real", "谷歌-A", "GOOGL.OQ", "291.95", "289.42", "291.50", "3437886", "0"],
        "rows": [
            "0930 291.83 514646",
            "0931 291.90 929703",
            "0932 291.69 1009987",
        ],
    }

    def test_parse_rows_to_us_day(self):
        from app.data_providers.free_realtime import replay

        day = replay.parse_tencent_us_minute(self.PAYLOAD, "2026-12-24")
        assert day["source"] == "tencent_us_minute"
        assert day["pre_close"] == 289.42
        bars = day["bars"]
        # ET 09:30 起相对 04:00 日界 = 330 分钟
        assert [b["m"] for b in bars] == [330, 331, 332]
        assert bars[0]["c"] == 291.83
        assert bars[0]["v"] == pytest.approx(5146.46)  # 股 → 手
        assert bars[0]["amt"] == pytest.approx(291.83 * 514646)
        assert bars[1]["o"] == 291.83 and bars[1]["h"] == 291.90
        assert bars[1]["v"] == pytest.approx((929703 - 514646) / 100.0)
        assert bars[2]["l"] == 291.69

    def test_date_mismatch_returns_empty(self):
        from app.data_providers.free_realtime import replay

        day = replay.parse_tencent_us_minute(self.PAYLOAD, "2026-12-23")
        assert day["bars"] == [] and day["pre_close"] is None

    def test_merged_day_prefers_local_on_same_minute(self, monkeypatch):
        from app.data_providers.free_realtime import replay

        date_str = "2026-12-24"
        local = replay._us_day_from_bars(
            [{"m": 332, "o": 291.70, "c": 291.75, "h": 291.80, "l": 291.70,
              "v": 10.0, "amt": 2917.0}],
            date_str, 289.42, "free_realtime",
        )
        monkeypatch.setattr(replay, "_local_realtime_day", lambda s, d: local)
        monkeypatch.setattr(replay, "_tencent_us_minute", lambda s: self.PAYLOAD)
        day = replay._us_tencent_merged_day("GOOGL.US", date_str)
        assert day is not None
        assert day["source"] == "tencent_us_minute+free_realtime"
        assert [b["m"] for b in day["bars"]] == [330, 331, 332]
        # 同一分钟以本地实时落盘为准 (OHLC/量额更精确)
        assert day["bars"][-1]["c"] == 291.75
        assert day["bars"][-1]["v"] == 10.0
        assert day["pre_close"] == 289.42

    def test_merged_day_falls_back_to_tencent_without_local(self, monkeypatch):
        from app.data_providers.free_realtime import replay

        monkeypatch.setattr(replay, "_local_realtime_day", lambda s, d: None)
        monkeypatch.setattr(replay, "_tencent_us_minute", lambda s: self.PAYLOAD)
        day = replay._us_tencent_merged_day("GOOGL.US", "2026-12-24")
        assert day is not None and day["source"] == "tencent_us_minute"
        assert len(day["bars"]) == 3
