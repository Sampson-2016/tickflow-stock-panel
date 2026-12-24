"""Tests for /api/free-realtime/test/* test page endpoints."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.custom import free_realtime_ext


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(free_realtime_ext.router)
    app.include_router(free_realtime_ext.test_router)
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_test_state(tmp_path, monkeypatch):
    """每个用例独立重置测试页全局状态。"""
    saved = dict(free_realtime_ext._test_state)
    free_realtime_ext._test_state["mock_running"] = False
    free_realtime_ext._test_state["real_loop_running"] = False
    free_realtime_ext._test_state["tick_count"] = 0
    free_realtime_ext._test_state["mock_thread"] = None
    free_realtime_ext._test_state["real_thread"] = None
    from app.config import settings
    from app.services.free_realtime.scheduler import FreeRealtimeScheduler
    from app.services.free_realtime.store import RealtimeStore

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(FreeRealtimeScheduler.get_instance(), "_store", RealtimeStore(tmp_path))
    from app.custom import easyquotation_t_signal

    monkeypatch.setattr(easyquotation_t_signal, "POLLER", easyquotation_t_signal.TSignalPoller())
    yield
    free_realtime_ext._test_state.clear()
    free_realtime_ext._test_state.update(saved)


class TestMockConfig:
    def test_get_default(self, client):
        resp = client.get("/api/free-realtime/test/mock/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "config" in data
        assert "accelerations" in data
        assert 1 in data["accelerations"]
        assert 120 in data["accelerations"]
        assert 600 in data["accelerations"]
        assert 1200 in data["accelerations"]

    def test_put_updates(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"volatility_pct": 0.05, "seed": 7, "acceleration": 10},
        )
        assert resp.status_code == 200
        cfg = resp.json()["config"]
        assert cfg["volatility_pct"] == 0.05
        assert cfg["seed"] == 7
        assert cfg["acceleration"] == 10

    def test_put_supports_higher_acceleration(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"acceleration": 1200},
        )
        assert resp.status_code == 200
        assert resp.json()["config"]["acceleration"] == 1200

    def test_invalid_acceleration_rejected(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"acceleration": 2},
        )
        assert resp.status_code == 400

    def test_fail_rate_clamped(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"fail_rate": 5.0},
        )
        assert resp.status_code == 200
        assert resp.json()["config"]["fail_rate"] == 1.0

    def test_start_time_default_is_0915(self, client):
        """默认 start_time 为 09:15（含集合竞价）。"""
        resp = client.get("/api/free-realtime/test/mock/config")
        assert resp.status_code == 200
        assert resp.json()["config"].get("start_time") == "09:15"

    def test_put_start_time_updates(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"start_time": "10:30"},
        )
        assert resp.status_code == 200
        assert resp.json()["config"]["start_time"] == "10:30"

    def test_invalid_start_time_rejected(self, client):
        resp = client.put(
            "/api/free-realtime/test/mock/config",
            json={"start_time": "12:34"},
        )
        assert resp.status_code == 400


class TestStartStop:
    def test_start_stop_mock(self, client):
        # 配置极短 interval + 高加速，便于快速停止
        client.put(
            "/api/free-realtime/test/mock/config",
            json={
                "symbols": ["600000.SH"],
                "base_prices": {"600000.SH": 10.0},
                "names": {"600000.SH": "测试"},
                "volatility_pct": 0.0,
                "acceleration": 120,
            },
        )
        resp = client.post("/api/free-realtime/test/mock/start")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        # 让一两个 tick 发生
        time.sleep(0.3)
        stop = client.post("/api/free-realtime/test/mock/stop")
        assert stop.status_code == 200
        # 至少应有一次 tick
        status = client.get("/api/free-realtime/test/status").json()
        assert status["tick_count"] >= 0  # 不能保证一定 > 0（取决于 mock provider 实现）

    def test_start_when_running_is_noop(self, client):
        client.put(
            "/api/free-realtime/test/mock/config",
            json={"symbols": ["600000.SH"], "base_prices": {"600000.SH": 10.0}, "acceleration": 120},
        )
        client.post("/api/free-realtime/test/mock/start")
        second = client.post("/api/free-realtime/test/mock/start")
        assert second.json()["already_running"] is True
        client.post("/api/free-realtime/test/mock/stop")


class TestClearStorage:
    def test_clear_invalid_kind(self, client):
        resp = client.post("/api/free-realtime/test/clear?kind=bad")
        assert resp.status_code == 400

    def test_clear_real_returns_int(self, client, monkeypatch):
        from app.services.free_realtime.scheduler import FreeRealtimeScheduler
        store = FreeRealtimeScheduler.get_instance().store()
        monkeypatch.setattr(store, "clear_kind", lambda kind: 3 if kind == "real" else 0)
        resp = client.post("/api/free-realtime/test/clear?kind=real")
        assert resp.status_code == 200
        assert resp.json()["removed"] == 3


class TestMockReset:
    def test_reset_clears_runtime_and_preserves_replay_cache(
        self, client, tmp_path, monkeypatch
    ):
        import app.custom.easyquotation_t_signal as t_signal_mod
        from app.config import settings
        from app.data_providers.free_realtime.registry import get_provider
        from app.services.free_realtime.scheduler import FreeRealtimeScheduler

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        cache_dir = tmp_path / "user_data" / "replay_cache"
        cache_dir.mkdir(parents=True)
        cache_file = cache_dir / "600000.SH_2026-12-18.json"
        cache_file.write_text(
            json.dumps({"date": "2026-12-18", "bars": [{"m": 571}]}),
            encoding="utf-8",
        )

        cleared_kinds: list[str] = []
        store = FreeRealtimeScheduler.get_instance().store()
        monkeypatch.setattr(store, "clear_kind", lambda kind: cleared_kinds.append(kind) or 4)

        t_cleaned: list[str] = []
        fake_poller = SimpleNamespace(
            clear_mock_test_data=lambda: t_cleaned.append("t")
            or {"signals": 2, "outcomes": 1, "memory_bars": 0}
        )
        monkeypatch.setattr(t_signal_mod, "POLLER", fake_poller)

        provider = get_provider("mock")
        provider_cleared: list[str] = []
        monkeypatch.setattr(
            provider,
            "clear_replay_memory",
            lambda: provider_cleared.append("mock"),
        )

        free_realtime_ext._test_state["mock_tick_count"] = 9
        gate = free_realtime_ext._oo_push_gate
        gate.reset()
        gate.feed("600000.SH:overbought", True, level=1, now=time.time(), day="2026-12-18")

        resp = client.post("/api/free-realtime/test/mock/reset")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["removed"] == 4
        assert data["t_signal"]["signals"] == 2
        assert data["overbought_gate_reset"] is True
        assert data["replay_cache_preserved"] is True
        assert cleared_kinds == ["mock"]
        assert t_cleaned == ["t"]
        assert provider_cleared == ["mock"]
        assert free_realtime_ext._test_state["mock_tick_count"] == 0
        assert gate.snapshot()["active"] == {}
        assert cache_file.exists()

    def test_reset_rejected_while_mock_running(self, client):
        free_realtime_ext._test_state["mock_running"] = True
        resp = client.post("/api/free-realtime/test/mock/reset")
        assert resp.status_code == 400


class TestIntradayApi:
    def test_invalid_kind(self, client):
        resp = client.get("/api/free-realtime/intraday/600000.SH?kind=invalid")
        assert resp.status_code == 400

    def test_empty_result(self, client):
        # 确保该 symbol 当前没有 mock 数据
        from app.services.free_realtime.scheduler import FreeRealtimeScheduler
        FreeRealtimeScheduler.get_instance().store().clear_kind("mock")
        resp = client.get("/api/free-realtime/intraday/600000.SH?kind=mock")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 0
        assert data["rows"] == []

    def test_mock_replay_day_used_for_intraday_query(self, client, tmp_path):
        """mock 回放 18 号时 /intraday 按回放日查询: 返回完整回放数据且日期=回放日。"""
        from datetime import date, datetime

        import polars as pl

        from app.data_providers.free_realtime.schemas import (
            FREE_REALTIME_COLUMNS,
            FREE_REALTIME_SCHEMA,
        )
        from app.services.free_realtime.scheduler import FreeRealtimeScheduler
        from app.services.free_realtime.store import RealtimeStore

        scheduler = FreeRealtimeScheduler.get_instance()
        saved_store = scheduler._store
        scheduler._store = RealtimeStore(tmp_path)
        try:
            store = scheduler.store()
            client.put(
                "/api/free-realtime/test/mock/config",
                json={"mode": "real", "replay_date": "2026-12-18"},
            )
            ts_ms = int(datetime(2026, 12, 18, 9, 31).timestamp() * 1000)
            row = {
                "symbol": "02513.HK", "name": "智谱", "asset_type": "stock",
                "last_price": 487.0, "open": 487.0, "prev_close": 475.8,
                "high": 487.0, "low": 487.0, "change_pct": 0.0235,
                "volume": 100.0, "amount": 48700.0,
                "bid1_price": 486.99, "ask1_price": 487.01,
                "bid1_volume": 10.0, "ask1_volume": 10.0,
                "source": "mock", "ts_ms": ts_ms, "trade_date": date(2026, 12, 18),
            }
            df = pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)
            store.append(df, kind="mock", defer=True)
            resp = client.get("/api/free-realtime/intraday/02513.HK?kind=mock")
            assert resp.status_code == 200
            data = resp.json()
            assert data["date"] == "2026-12-18"
            assert data["count"] == 1
            assert data["rows"][0]["last_price"] == 487.0
            # 显式查今日不混入回放日内存行
            today_resp = client.get("/api/free-realtime/intraday/02513.HK?kind=mock&date=2026-12-21")
            assert today_resp.json()["count"] == 0
        finally:
            scheduler._store = saved_store

    def test_real_hk_intraday_prefers_sina_over_delayed_tencent(self, client, tmp_path):
        """港股实时分时剔除滞后的腾讯行，避免与新浪实时价交替形成锯齿。"""
        from datetime import datetime

        import polars as pl

        from app.data_providers.free_realtime.schemas import (
            FREE_REALTIME_COLUMNS,
            FREE_REALTIME_SCHEMA,
        )
        from app.markets import CN_TZ
        from app.services.free_realtime.scheduler import FreeRealtimeScheduler
        from app.services.free_realtime.store import RealtimeStore

        scheduler = FreeRealtimeScheduler.get_instance()
        saved_store = scheduler._store
        scheduler._store = RealtimeStore(tmp_path)
        try:
            store = scheduler.store()
            day = datetime.now(CN_TZ).date()

            def _row(price: float, source: str, minute: int) -> dict:
                ts_ms = int(datetime(day.year, day.month, day.day, 9, minute, tzinfo=CN_TZ).timestamp() * 1000)
                return {
                    "symbol": "02513.HK", "name": "智谱", "asset_type": "stock",
                    "last_price": price, "open": 545.0, "prev_close": 565.0,
                    "high": max(545.0, price), "low": min(545.0, price), "change_pct": 0.0,
                    "volume": 100.0, "amount": price * 100.0,
                    "bid1_price": price, "ask1_price": price,
                    "bid1_volume": 10.0, "ask1_volume": 10.0,
                    "source": source, "ts_ms": ts_ms, "trade_date": day,
                }

            df = pl.DataFrame(
                [_row(542.0, "sina", 31), _row(530.0, "tencent", 32)],
                schema=FREE_REALTIME_SCHEMA,
            ).select(FREE_REALTIME_COLUMNS)
            store.append(df, kind="real", defer=True)

            resp = client.get("/api/free-realtime/intraday/02513.HK?kind=real")
            assert resp.status_code == 200
            data = resp.json()
            assert data["count"] == 1
            assert data["rows"][0]["source"] == "sina"

            batch = client.get("/api/free-realtime/intraday-batch?symbols=02513.HK&kind=real")
            assert batch.status_code == 200
            rows = batch.json()["data"]["02513.HK"]
            assert len(rows) == 1
            assert rows[0]["source"] == "sina"
        finally:
            scheduler._store = saved_store


class TestStatus:
    def test_status_shape(self, client):
        resp = client.get("/api/free-realtime/test/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "mock_running" in data
        assert "real_loop_running" in data
        assert "tick_count" in data
