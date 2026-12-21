"""真实分时回放缓存复用测试。"""
from __future__ import annotations

import json
import time

import pytest

from app.config import settings
from app.data_providers.free_realtime import replay


def _day(date_str: str, close: float = 10.1) -> dict:
    return {
        "date": date_str,
        "pre_close": 10.0,
        "bars": [
            {
                "m": 571,
                "span": 1,
                "o": 10.0,
                "c": close,
                "h": close,
                "l": 10.0,
                "v": 100.0,
                "amt": 100000.0,
            }
        ],
        "source": "tencent",
    }


@pytest.fixture(autouse=True)
def _isolate_replay_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    replay._raw_cache.clear()
    replay._dates_cache.clear()
    yield
    replay._raw_cache.clear()
    replay._dates_cache.clear()


def _cache_dir(tmp_path):
    d = tmp_path / "user_data" / "replay_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_fetch_minute_bars_reads_disk_cache_without_network(tmp_path, monkeypatch):
    day = _day("2026-12-18")
    _cache_dir(tmp_path).joinpath("600000.SH_2026-12-18.json").write_text(
        json.dumps(day), encoding="utf-8"
    )
    calls: list[str] = []

    def fail(*args, **kwargs):
        calls.append("network")
        raise AssertionError("cache hit must not hit network")

    monkeypatch.setattr(replay, "_tencent_mkline", fail)
    monkeypatch.setattr(replay, "_sina_kline", fail)

    assert replay.fetch_minute_bars("600000.SH", "2026-12-18") == day
    assert calls == []


def test_fetch_minute_bars_fetches_only_when_missing(tmp_path, monkeypatch):
    calls: list[tuple[str, str, int]] = []

    def fake_tencent(symbol, klt, count):
        calls.append((symbol, klt, count))
        if klt != "m1":
            return []
        return [
            ["202612180931", 10.0, 10.1, 10.2, 9.9, 100.0],
            ["202612180932", 10.1, 10.2, 10.3, 10.0, 120.0],
        ]

    monkeypatch.setattr(replay, "_tencent_mkline", fake_tencent)
    monkeypatch.setattr(replay, "_sina_kline", lambda *a, **k: [])

    first = replay.fetch_minute_bars("600000.SH", "2026-12-18")
    assert first is not None
    assert first["bars"][0]["c"] == 10.1
    assert calls == [("600000.SH", "m1", 800)]
    cache_file = _cache_dir(tmp_path) / "600000.SH_2026-12-18.json"
    assert cache_file.exists()

    second = replay.fetch_minute_bars("600000.SH", "2026-12-18")
    assert second == first
    assert len(calls) == 1


def test_list_replay_dates_falls_back_to_local_bar_cache(tmp_path, monkeypatch):
    _cache_dir(tmp_path).joinpath("600000.SH_2026-12-18.json").write_text(
        json.dumps(_day("2026-12-18")), encoding="utf-8"
    )
    calls: list[str] = []

    def fail(*args, **kwargs):
        calls.append("network")
        raise RuntimeError("offline")

    monkeypatch.setattr(replay, "_tencent_mkline", fail)

    dates = replay.list_replay_dates("600000.SH")
    assert dates == ["2026-12-18"]
    assert calls == ["network"]


def test_list_replay_dates_uses_fresh_meta_cache_without_network(tmp_path, monkeypatch):
    cache_dir = _cache_dir(tmp_path)
    cache_dir.joinpath("600000.SH_2026-12-18.json").write_text(
        json.dumps(_day("2026-12-18")), encoding="utf-8"
    )
    cache_dir.joinpath("_dates_600000.SH.json").write_text(
        json.dumps(
            {"updated_at": time.time(), "dates": ["2026-12-19"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    def fail(*args, **kwargs):
        calls.append("network")
        raise AssertionError("fresh meta cache must not hit network")

    monkeypatch.setattr(replay, "_tencent_mkline", fail)

    dates = replay.list_replay_dates("600000.SH")
    assert dates == ["2026-12-19", "2026-12-18"]
    assert calls == []


def test_list_replay_dates_merges_network_and_local_dates(tmp_path, monkeypatch):
    _cache_dir(tmp_path).joinpath("600000.SH_2026-12-18.json").write_text(
        json.dumps(_day("2026-12-18")), encoding="utf-8"
    )
    calls: list[str] = []

    def fake_tencent(symbol, klt, count):
        calls.append(klt)
        return [["202612190931", 10.0, 10.1, 10.2, 9.9, 100.0]]

    monkeypatch.setattr(replay, "_tencent_mkline", fake_tencent)

    dates = replay.list_replay_dates("600000.SH")
    assert dates == ["2026-12-19", "2026-12-18"]
    assert calls == ["m15"]
    meta = json.loads(
        (_cache_dir(tmp_path) / "_dates_600000.SH.json").read_text(encoding="utf-8")
    )
    assert meta["dates"] == ["2026-12-19", "2026-12-18"]
