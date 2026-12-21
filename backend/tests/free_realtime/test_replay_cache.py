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


def test_hk_fetch_minute_bars_uses_eastmoney_and_cached(tmp_path, monkeypatch):
    calls: list[tuple[str, int, int]] = []
    rows = [
        "2026-12-18 16:00,510.000,520.000,521.000,509.000,100000,52000000.000,2.0",
        "2026-12-21 09:31,524.000,530.000,533.000,522.500,455700,240342400.000,2.06",
        "2026-12-21 09:32,530.000,528.000,531.000,527.000,200000,105600000.000,0.75",
    ]

    def fake_eastmoney(symbol, span_min, count):
        calls.append((symbol, span_min, count))
        if span_min != 1:
            return []
        return rows

    def fail_tencent(*args, **kwargs):
        raise AssertionError("HK replay must not call tencent mkline")

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fake_eastmoney)
    monkeypatch.setattr(replay, "_tencent_mkline", fail_tencent)

    first = replay.fetch_minute_bars("02513.HK", "2026-12-21")
    assert first is not None
    assert first["source"] == "eastmoney"
    assert first["pre_close"] == 520.0
    assert len(first["bars"]) == 2
    assert first["bars"][0]["m"] == 571
    assert first["bars"][0]["v"] == 4557.0  # 455700 股 / 100 = 手
    assert first["bars"][0]["amt"] == 240342400.0
    assert calls == [("02513.HK", 1, 1000)]

    second = replay.fetch_minute_bars("02513.HK", "2026-12-21")
    assert second == first
    assert calls == [("02513.HK", 1, 1000)]
    assert (_cache_dir(tmp_path) / "02513.HK_2026-12-21.json").exists()


def test_hk_fetch_minute_bars_fills_prev_close_from_coarser_klt(tmp_path, monkeypatch):
    calls: list[int] = []

    def fake_eastmoney(symbol, span_min, count):
        calls.append(span_min)
        if span_min == 1:
            return [
                "2026-12-21 09:31,524.000,530.000,533.000,522.500,455700,240342400.000,2.06",
            ]
        if span_min == 5:
            return [
                "2026-12-18 16:00,515.000,520.000,521.000,509.000,100000,52000000.000,2.0",
            ]
        return []

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fake_eastmoney)
    day = replay.fetch_minute_bars("02513.HK", "2026-12-21")
    assert day is not None
    assert day["pre_close"] == 520.0
    assert calls == [1, 5]


def test_hk_fetch_minute_bars_falls_back_from_empty_klt1(tmp_path, monkeypatch):
    calls: list[int] = []

    def fake_eastmoney(symbol, span_min, count):
        calls.append(span_min)
        if span_min == 1:
            return []
        if span_min == 5:
            return [
                "2026-12-18 16:00,515.000,520.000,521.000,509.000,100000,52000000.000,2.0",
                "2026-12-21 09:35,524.000,526.000,528.000,522.500,455700,240342400.000,1.0",
            ]
        return []

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fake_eastmoney)
    day = replay.fetch_minute_bars("02513.HK", "2026-12-21")
    assert day is not None
    assert calls == [1, 5]
    assert day["source"] == "eastmoney"
    assert day["pre_close"] == 520.0
    assert day["bars"][0]["span"] == 5


def test_hk_list_replay_dates_uses_eastmoney(tmp_path, monkeypatch):
    calls: list[tuple[str, int, int]] = []

    def fake_eastmoney(symbol, span_min, count):
        calls.append((symbol, span_min, count))
        return [
            "2026-12-18 15:45,515.000,520.000,521.000,509.000,100000,52000000.000,2.0",
            "2026-12-21 09:45,524.000,530.000,533.000,522.500,455700,240342400.000,2.06",
        ]

    def fail_tencent(*args, **kwargs):
        raise AssertionError("HK dates must not call tencent mkline")

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fake_eastmoney)
    monkeypatch.setattr(replay, "_tencent_mkline", fail_tencent)

    dates = replay.list_replay_dates("02513.HK")
    assert dates == ["2026-12-21", "2026-12-18"]
    assert calls == [("02513.HK", 15, 1000)]


def test_hk_list_replay_dates_falls_back_to_local_on_error(tmp_path, monkeypatch):
    _cache_dir(tmp_path).joinpath("02513.HK_2026-12-18.json").write_text(
        json.dumps(_day("2026-12-18")), encoding="utf-8"
    )

    def fail(*args, **kwargs):
        raise RuntimeError("remote disconnected")

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fail)
    monkeypatch.setattr(replay, "_tencent_hk_minute", fail)
    monkeypatch.setattr(replay, "_tencent_hk_days", fail)
    assert replay.list_replay_dates("02513.HK") == ["2026-12-18"]


def test_hk_fetch_minute_bars_falls_back_to_tencent_current_day(tmp_path, monkeypatch):
    calls: list[str] = []

    def fail_eastmoney(*args, **kwargs):
        calls.append("eastmoney")
        raise RuntimeError("remote disconnected")

    def fake_minute(symbol):
        calls.append(symbol)
        return {
            "date": "2026-12-21",
            "qt": ["100", "智谱", "02513", "530.000", "520.000"],
            "rows": [
                "0930 524.000 100000 52400000.000",
                "0931 530.000 190000 99520000.000",
            ],
        }

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fail_eastmoney)
    monkeypatch.setattr(replay, "_tencent_hk_minute", fake_minute)
    day = replay.fetch_minute_bars("02513.HK", "2026-12-21")
    assert day is not None
    assert day["source"] == "tencent_minute"
    assert day["pre_close"] == 520.0
    assert len(day["bars"]) == 2
    assert day["bars"][0]["m"] == 570
    assert day["bars"][0]["v"] == 1000.0
    assert day["bars"][1]["c"] == 530.0
    assert day["bars"][1]["v"] == 900.0
    assert calls == ["eastmoney", "eastmoney", "eastmoney", "02513.HK"]


def test_hk_list_replay_dates_uses_tencent_minute_when_eastmoney_fails(
    tmp_path, monkeypatch
):
    def fail_eastmoney(*args, **kwargs):
        raise RuntimeError("remote disconnected")

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fail_eastmoney)
    monkeypatch.setattr(replay, "_tencent_hk_minute", lambda symbol: {
        "date": "2026-12-21", "qt": [], "rows": ["0930 524.000 100000 52400000.000"],
    })
    monkeypatch.setattr(replay, "_tencent_hk_days", lambda symbol: {})
    assert replay.list_replay_dates("02513.HK") == ["2026-12-21"]


def test_hk_fetch_historical_day_uses_tencent_day_query(tmp_path, monkeypatch):
    calls: list[str] = []

    def fail_eastmoney(*args, **kwargs):
        calls.append("eastmoney")
        raise RuntimeError("remote disconnected")

    def fake_minute(symbol):
        calls.append("minute")
        return {
            "date": "2026-12-21", "qt": [], "rows": ["0930 524.000 100000 52400000.000"],
        }

    def fake_days(symbol):
        calls.append("days")
        return {
            "2026-12-18": {
                "prec": "475.800",
                "rows": [
                    "0930 487.000 80200 39057400.000",
                    "0931 481.200 358235 175049090.000",
                    "1600 510.000 14585050 7245054717.700",
                ],
            }
        }

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fail_eastmoney)
    monkeypatch.setattr(replay, "_tencent_hk_minute", fake_minute)
    monkeypatch.setattr(replay, "_tencent_hk_days", fake_days)
    day = replay.fetch_minute_bars("02513.HK", "2026-12-18")
    assert day is not None
    assert day["source"] == "tencent_day"
    assert day["pre_close"] == 475.8
    assert [b["c"] for b in day["bars"]] == [487.0, 481.2, 510.0]
    assert day["bars"][0]["m"] == 570
    assert calls == ["eastmoney", "eastmoney", "eastmoney", "minute", "days"]
    assert (_cache_dir(tmp_path) / "02513.HK_2026-12-18.json").exists()


def test_hk_list_replay_dates_includes_tencent_day_history(tmp_path, monkeypatch):
    def fail_eastmoney(*args, **kwargs):
        raise RuntimeError("remote disconnected")

    monkeypatch.setattr(replay, "_eastmoney_hk_kline", fail_eastmoney)
    monkeypatch.setattr(replay, "_tencent_hk_minute", lambda symbol: None)
    monkeypatch.setattr(replay, "_tencent_hk_days", lambda symbol: {
        "2026-12-21": {"prec": "510.000", "rows": ["0930 524.000 100000 52400000.000"]},
        "2026-12-18": {"prec": "475.800", "rows": ["0930 487.000 80200 39057400.000"]},
        "2026-12-17": {"prec": "441.800", "rows": ["0930 454.200 36100 16396620.000"]},
    })
    assert replay.list_replay_dates("02513.HK") == [
        "2026-12-21", "2026-12-18", "2026-12-17",
    ]
