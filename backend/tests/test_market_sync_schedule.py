"""港美股自动同步调度：偏好、时区(美股收盘后)、维表兜底。"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.jobs import daily_pipeline
from app.services import instrument_sync, kline_sync, preferences

CN_TZ = timezone(timedelta(hours=8))


@pytest.fixture
def prefs_tmp(tmp_path, monkeypatch):
    def _path():
        p = tmp_path / "user_data"
        p.mkdir(parents=True, exist_ok=True)
        return p / "preferences.json"

    monkeypatch.setattr(preferences, "_path", _path)
    preferences._invalidate_cache()
    return tmp_path


def test_default_schedules_are_after_market_close(prefs_tmp):
    scheds = preferences.get_market_sync_schedules()
    assert scheds["hk"] == {"enabled": True, "hour": 17, "minute": 0,
                            "timezone": "Asia/Shanghai"}
    # 美股按美东时间, 而非北京时间 —— 收盘 16:00 之后
    assert scheds["us"] == {"enabled": True, "hour": 17, "minute": 30,
                            "timezone": "America/New_York"}


def test_set_schedule_clamps_before_close_and_persists(prefs_tmp):
    cur = preferences.set_market_sync_schedule("us", hour=10, minute=0)
    assert (cur["hour"], cur["minute"]) == (16, 15)  # 不早于收盘后 16:15
    assert cur["timezone"] == "America/New_York"  # 时区不可被用户改掉

    preferences.set_market_sync_schedule("hk", enabled=False)
    scheds = preferences.get_market_sync_schedules()
    assert scheds["hk"]["enabled"] is False
    assert scheds["us"]["hour"] == 16

    with pytest.raises(ValueError):
        preferences.get_market_sync_schedule("cn")


def test_us_job_trigger_is_new_york_and_follows_dst(prefs_tmp):
    """美东 17:30 全年固定, 北京时间随夏令时 05:30 / 06:30 次日。"""
    sched = AsyncIOScheduler(timezone="Asia/Shanghai")
    daily_pipeline._register_market_sync_job(
        sched, None, "us", preferences.get_market_sync_schedule("us")
    )
    trigger = sched.get_job("market_sync_us").trigger
    assert str(trigger.timezone) == "America/New_York"

    def next_beijing(iso_day: str):
        now = datetime.fromisoformat(iso_day).replace(tzinfo=CN_TZ)
        nxt = trigger.get_next_fire_time(None, now)
        return nxt.astimezone(CN_TZ)

    winter = next_beijing("2026-01-15T12:00:00")
    assert (winter.hour, winter.minute) == (6, 30)  # 冬令时
    summer = next_beijing("2026-07-15T12:00:00")
    assert (summer.hour, summer.minute) == (5, 30)  # 夏令时


def test_disable_removes_job(prefs_tmp):
    sched = AsyncIOScheduler(timezone="Asia/Shanghai")
    cfg = preferences.get_market_sync_schedule("hk")
    daily_pipeline._register_market_sync_job(sched, None, "hk", cfg)
    assert sched.get_job("market_sync_hk") is not None

    cfg = preferences.set_market_sync_schedule("hk", enabled=False)
    daily_pipeline._register_market_sync_job(sched, None, "hk", cfg)
    assert sched.get_job("market_sync_hk") is None


def test_market_sync_falls_back_to_full_instruments_sync(tmp_path, monkeypatch):
    """维表为空时必须全量同步(不带 markets),否则会抹掉其它市场已有行。"""
    calls: list = []

    class FakeRepo:
        def __init__(self):
            self.store = SimpleNamespace(data_dir=tmp_path)
            self.reads = 0

        def get_instruments_asset(self, asset, market):
            self.reads += 1
            if self.reads == 1:
                return pl.DataFrame({"symbol": []}, schema={"symbol": pl.Utf8})
            return pl.DataFrame({"symbol": ["NVDA.US"]})

        def refresh_cache(self):
            pass

    monkeypatch.setattr(
        instrument_sync, "sync_instruments",
        lambda data_dir, markets=None: calls.append(markets) or 2,
    )
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", lambda repo: None)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda table=None: None)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", lambda *a, **kw: pl.DataFrame())

    result = daily_pipeline.run_market_sync("us", FakeRepo())
    assert calls == [None], "维表兜底必须同步全部市场"
    assert result["universe"] == 1


def test_incremental_narrows_range_to_recent_days(tmp_path, monkeypatch):
    """自动同步只补最近一段, 不每天重拉 400 天全市场。"""
    (tmp_path / "kline_daily_us" / "date=2026-12-20").mkdir(parents=True)

    class Repo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_instruments_asset(self, asset, market):
            return pl.DataFrame({"symbol": ["NVDA.US"]})

    captured = {}

    def fake_batch(*a, **kw):
        captured["start"] = kw["start_time"]
        return pl.DataFrame()

    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda table=None: None)
    monkeypatch.setattr(kline_sync, "sync_daily_batch", fake_batch)

    daily_pipeline.run_market_sync("us", Repo(), incremental=True)
    assert captured["start"].date().isoformat() == "2026-12-10"
