"""Tests for app.data_providers.free_realtime.mock.MockProvider."""
from __future__ import annotations

import pytest

from app.data_providers.free_realtime.mock import MockProvider


def _make_provider(**kwargs) -> MockProvider:
    config = {
        "symbols": ["600000.SH"],
        "base_prices": {"600000.SH": 10.0},
        "names": {"600000.SH": "浦发银行"},
        "volatility_pct": 0.01,  # 1%
        "fail_rate": 0.0,
        "seed": 42,
        "interval_seconds": 1.0,
        "acceleration": 1,
    }
    config.update(kwargs)
    return MockProvider(config)


class TestMockProvider:
    def test_name(self):
        assert _make_provider().name == "mock"

    def test_get_realtime_basic(self):
        provider = _make_provider()
        df = provider.get_realtime(["600000.SH"])
        assert df.height == 1
        row = df.row(0, named=True)
        assert row["symbol"] == "600000.SH"
        assert row["name"] == "浦发银行"
        assert row["last_price"] is not None
        assert row["source"] == "mock"

    def test_empty_symbols(self):
        provider = _make_provider()
        assert provider.get_realtime([]).is_empty()

    def test_base_price_initial(self):
        """首次调用应以 base_price 为起点。"""
        provider = _make_provider(base_prices={"600000.SH": 10.0})
        df = provider.get_realtime(["600000.SH"])
        assert df.row(0, named=True)["last_price"] == pytest.approx(10.0)

    def test_random_walk_step_size(self):
        """单步变动 ≤ 区间 5%（volatility_pct=1% 时，|Δ| ≤ 0.01*price）。"""
        provider = _make_provider(
            base_prices={"600000.SH": 100.0}, volatility_pct=0.01, seed=7
        )
        prev = 100.0
        for _ in range(50):
            df = provider.get_realtime(["600000.SH"])
            cur = df.row(0, named=True)["last_price"]
            if prev is not None and prev > 0:
                # 变动幅度应 ≤ 5%（保守上限）
                assert abs(cur - prev) / prev <= 0.05
            prev = cur

    def test_deterministic_with_same_seed(self):
        """相同 seed 应产生确定性序列。"""
        p1 = _make_provider(seed=123)
        p2 = _make_provider(seed=123)
        seq1 = [p1.get_realtime(["600000.SH"]).row(0, named=True)["last_price"] for _ in range(10)]
        seq2 = [p2.get_realtime(["600000.SH"]).row(0, named=True)["last_price"] for _ in range(10)]
        assert seq1 == seq2

    def test_fail_injection(self):
        """fail_rate=1.0 时所有标的失败，返回空 DataFrame。"""
        provider = _make_provider(fail_rate=1.0)
        df = provider.get_realtime(["600000.SH"])
        assert df.is_empty()

    def test_partial_fail_injection(self):
        """fail_rate=0.5 时多次调用应有成功也有失败（统计性）。"""
        provider = _make_provider(fail_rate=0.5, seed=42)
        successes = 0
        for _ in range(200):
            df = provider.get_realtime(["600000.SH"])
            if not df.is_empty():
                successes += 1
        # 不是全失败也不是全成功
        assert 0 < successes < 200

    def test_unknown_symbol_uses_fallback_price(self):
        """未配置 base_price 的标的应用 10.0 作为兜底价。"""
        provider = MockProvider({
            "symbols": ["000001.SZ"],
            "base_prices": {},
            "names": {"000001.SZ": "平安银行"},
            "volatility_pct": 0.01,
            "fail_rate": 0.0,
            "seed": 1,
            "interval_seconds": 1.0,
            "acceleration": 1,
        })
        df = provider.get_realtime(["000001.SZ"])
        assert df.row(0, named=True)["last_price"] == pytest.approx(10.0)

    def test_multiple_symbols(self):
        provider = _make_provider(
            symbols=["600000.SH", "000001.SZ"],
            base_prices={"600000.SH": 10.0, "000001.SZ": 12.0},
            names={"600000.SH": "浦发银行", "000001.SZ": "平安银行"},
        )
        df = provider.get_realtime(["600000.SH", "000001.SZ"])
        assert df.height == 2


class TestMockClock:
    """虚拟时钟：start_time 配置后每次 get_realtime 推进 base interval。"""

    def test_no_start_time_uses_real_time(self):
        """未配置 start_time 时使用真实时间（mock_clock 为 None）。"""
        provider = _make_provider()
        assert provider.mock_clock() is None
        df = provider.get_realtime(["600000.SH"])
        # ts_ms 接近当前真实时间（±5s）
        import time
        now_ms = int(time.time() * 1000)
        assert abs(df.row(0, named=True)["ts_ms"] - now_ms) < 5000

    def test_start_time_init_clock(self):
        """start_time 配置后 mock_clock 初始化为今日+start_time。"""
        provider = _make_provider(start_time="09:15")
        clk = provider.mock_clock()
        assert clk is not None
        assert clk.hour == 9 and clk.minute == 15

    def test_each_call_advances_clock_by_base(self):
        """每次 get_realtime 推进一个 base interval（默认 1 秒）。"""
        provider = _make_provider(start_time="09:15", interval_seconds=60.0)
        # 第一次推进 60s 后的 ts_ms
        df1 = provider.get_realtime(["600000.SH"])
        ts1 = df1.row(0, named=True)["ts_ms"]
        # 第二次再推进 60s
        df2 = provider.get_realtime(["600000.SH"])
        ts2 = df2.row(0, named=True)["ts_ms"]
        assert ts2 - ts1 == 60_000  # 60 秒 * 1000

    def test_invalid_start_time_ignored(self):
        """非法 start_time 被忽略，回退到真实时间。"""
        provider = _make_provider(start_time="not-a-time")
        assert provider.mock_clock() is None

    def test_set_mock_clock_overrides(self):
        """set_mock_clock 外部强制设置虚拟时钟。

        语义：mock_clock 一旦非 None（不论 start_time 配置还是外部设置），
        get_realtime 都会自动推进一个 base interval。
        """
        from datetime import datetime

        from app.markets import CN_TZ

        provider = _make_provider(interval_seconds=60.0)
        target = datetime(2026, 10, 24, 10, 30, tzinfo=CN_TZ)
        provider.set_mock_clock(target)
        assert provider.mock_clock() == target
        # 第一次 get_realtime 会推进 60s 后使用：ts = target + 60s
        df = provider.get_realtime(["600000.SH"])
        expected = int((target.timestamp() + 60) * 1000)
        assert df.row(0, named=True)["ts_ms"] == expected
        # 内部 mock_clock 已推进
        assert provider.mock_clock() is not None
        assert (provider.mock_clock() - target).total_seconds() == 60.0

    def test_step_mock_clock(self):
        """step_mock_clock 手动推进时钟（仅 start_time 配置时生效）。"""
        provider = _make_provider(start_time="09:15")
        before = provider.mock_clock()
        provider.step_mock_clock(120.0)
        after = provider.mock_clock()
        assert (after - before).total_seconds() == 120.0

    def test_step_mock_clock_ignored_without_start_time(self):
        """未配置 start_time 时 step_mock_clock 不生效。"""
        provider = _make_provider()
        provider.step_mock_clock(60.0)
        assert provider.mock_clock() is None

class TestRealReplay:
    """mode=real: 按 replay_date 取真实分钟 bar, 不存在的日期才回退随机游走。"""

    def test_replay_uses_fetched_day_bars_on_replay_date(self, monkeypatch):
        from app.data_providers.free_realtime import replay

        day = {
            "date": "2026-12-18",
            "pre_close": 475.8,
            "source": "tencent_day",
            "bars": [
                {"m": 570, "span": 1, "o": 487.0, "c": 487.0, "h": 487.0,
                 "l": 487.0, "v": 802.0, "amt": 39057400.0},
                {"m": 571, "span": 1, "o": 487.0, "c": 481.2, "h": 487.0,
                 "l": 481.2, "v": 2780.0, "amt": 135991690.0},
            ],
        }
        calls: list[tuple[str, str]] = []

        def fake_fetch(symbol, date_str, use_cache=True):
            calls.append((symbol, date_str))
            return day if date_str == "2026-12-18" else None

        monkeypatch.setattr(replay, "fetch_minute_bars", fake_fetch)
        provider = _make_provider(
            mode="real",
            replay_date="2026-12-18",
            start_time="09:29",
            interval_seconds=60.0,
            base_prices={"02513.HK": 10.0},
            names={"02513.HK": "智谱"},
        )
        df1 = provider.get_realtime(["02513.HK"])
        row1 = df1.row(0, named=True)
        assert row1["last_price"] == pytest.approx(487.0)
        assert row1["prev_close"] == pytest.approx(475.8)
        assert row1["open"] == pytest.approx(487.0)
        assert str(row1["trade_date"]) == "2026-12-18"
        df2 = provider.get_realtime(["02513.HK"])
        row2 = df2.row(0, named=True)
        assert row2["last_price"] == pytest.approx(481.2)
        assert calls == [("02513.HK", "2026-12-18")]


class TestUsMockSession:
    """美股 mock 按美东本地时段（09:30-16:00 ET）自动处理夏令时/冬令时。"""

    def test_us_winter_open_in_beijing_2230(self):
        from datetime import datetime

        from app.markets import CN_TZ

        provider = _make_provider(
            base_prices={"NVDA.US": 135.0},
            interval_seconds=60.0,
        )
        # 冬令时 EST：美东 09:30 = 北京 22:30
        provider.set_mock_clock(datetime(2026, 12, 23, 22, 30, tzinfo=CN_TZ))
        df = provider.get_realtime(["NVDA.US"])
        assert df.height == 1
        row = df.row(0, named=True)
        assert str(row["trade_date"]) == "2026-12-23"

    def test_us_winter_premarket_still_streams(self):
        """24×5 全时段：冬令时北京 21:30 = 美东 08:30 盘前，同样产生行情。"""
        from datetime import datetime

        from app.markets import CN_TZ

        provider = _make_provider(base_prices={"NVDA.US": 135.0}, interval_seconds=60.0)
        provider.set_mock_clock(datetime(2026, 12, 23, 21, 30, tzinfo=CN_TZ))
        df = provider.get_realtime(["NVDA.US"])
        assert df.height == 1
        row = df.row(0, named=True)
        assert str(row["trade_date"]) == "2026-12-23"

    def test_us_overnight_rel_minute_and_trade_date(self):
        """美东 20:00 夜盘起算相对分钟 960，跨 ET 04:00 归下一交易日。"""
        from datetime import datetime

        from app.data_providers.free_realtime.mock import _bar_minute_of
        from app.markets import US_TZ

        assert _bar_minute_of("NVDA.US", datetime(2026, 12, 23, 4, 0, tzinfo=US_TZ)) == 0
        assert _bar_minute_of("NVDA.US", datetime(2026, 12, 23, 20, 30, tzinfo=US_TZ)) == 990
        provider = _make_provider(base_prices={"NVDA.US": 135.0}, interval_seconds=60.0)
        provider.set_mock_clock(datetime(2026, 12, 23, 19, 59, tzinfo=US_TZ))
        df1 = provider.get_realtime(["NVDA.US"])
        provider.set_mock_clock(datetime(2026, 12, 24, 3, 55, tzinfo=US_TZ))
        df2 = provider.get_realtime(["NVDA.US"])
        assert str(df1.row(0, named=True)["trade_date"]) == "2026-12-23"
        assert str(df2.row(0, named=True)["trade_date"]) == "2026-12-23"
        # 04:00 ET 后进入下一交易日
        provider.set_mock_clock(datetime(2026, 12, 24, 4, 1, tzinfo=US_TZ))
        df3 = provider.get_realtime(["NVDA.US"])
        assert str(df3.row(0, named=True)["trade_date"]) == "2026-12-24"

    def test_align_replay_start_snaps_us_session_anchors(self):
        """replay_date 回放时起点按美东时段锚点对齐，夜盘锚点落在北京次日早晨。"""
        from datetime import datetime

        from app.markets import CN_TZ

        provider = _make_provider(
            mode="real",
            replay_date="2026-12-23",
            base_prices={"NVDA.US": 135.0},
        )
        # 冬令时：美东 04:00 = 北京 17:00；09:30 = 22:30；20:00 = 次日 09:00
        pre = provider.align_replay_start(datetime(2026, 12, 23, 16, 0, tzinfo=CN_TZ), ["NVDA.US"])
        assert pre == datetime(2026, 12, 23, 17, 0, tzinfo=CN_TZ)
        regular = provider.align_replay_start(datetime(2026, 12, 23, 21, 30, tzinfo=CN_TZ), ["NVDA.US"])
        assert regular == datetime(2026, 12, 23, 22, 30, tzinfo=CN_TZ)
        night = provider.align_replay_start(datetime(2026, 12, 23, 9, 15, tzinfo=CN_TZ), ["NVDA.US"])
        assert night == datetime(2026, 12, 24, 9, 0, tzinfo=CN_TZ)
        # 混合批次不挪动日期
        mixed = provider.align_replay_start(datetime(2026, 12, 23, 9, 15, tzinfo=CN_TZ), ["NVDA.US", "600000.SH"])
        assert mixed == datetime(2026, 12, 23, 9, 15, tzinfo=CN_TZ)

    def test_us_summer_open_in_beijing_2130(self):
        from datetime import datetime

        from app.markets import CN_TZ

        provider = _make_provider(
            base_prices={"NVDA.US": 135.0},
            interval_seconds=60.0,
        )
        # 夏令时 EDT：美东 09:30 = 北京 21:30
        provider.set_mock_clock(datetime(2026, 7, 15, 21, 30, tzinfo=CN_TZ))
        df = provider.get_realtime(["NVDA.US"])
        assert df.height == 1
        assert str(df.row(0, named=True)["trade_date"]) == "2026-07-15"

    def test_us_real_replay_uses_et_bar_minutes(self, monkeypatch):
        from app.data_providers.free_realtime import replay

        day = {
            "date": "2026-12-23",
            "pre_close": 134.93,
            "source": "eastmoney_us",
            # m = 相对美东 04:00 日界的结束分钟（335 = 09:35 ET，span=5 覆盖 09:30-09:35）
            "bars": [
                {"m": 335, "span": 5, "o": 134.0, "c": 134.5, "h": 134.6,
                 "l": 133.9, "v": 100.0, "amt": 1345000.0},
                {"m": 340, "span": 5, "o": 134.5, "c": 135.0, "h": 135.1,
                 "l": 134.4, "v": 120.0, "amt": 1620000.0},
            ],
        }
        monkeypatch.setattr(replay, "fetch_minute_bars", lambda *a, **k: day)
        provider = _make_provider(
            mode="real",
            replay_date="2026-12-23",
            start_time="22:30",
            interval_seconds=300.0,
            base_prices={"NVDA.US": 100.0},
        )
        df = provider.get_realtime(["NVDA.US"])
        row = df.row(0, named=True)
        assert str(row["trade_date"]) == "2026-12-23"
        assert row["prev_close"] == pytest.approx(134.93)
        assert row["last_price"] > 134.0
