"""Tests for app.services.free_realtime.scheduler (CircuitBreaker + SymbolCollector)."""
from __future__ import annotations

import time
from datetime import datetime

from app.services.free_realtime.scheduler import (
    CircuitBreaker,
    FreeRealtimeScheduler,
    SymbolCollector,
    is_auction_now,
    is_capture_now,
    is_symbol_auction_now,
    is_symbol_capture_now,
)


class TestCaptureSession:
    """is_capture_now 覆盖 9:15-11:30 + 13:00-15:00（含集合竞价）。"""

    def _dt(self, h: int, m: int) -> datetime:
        return datetime(2026, 10, 23, h, m)  # 周五 (工作日)

    def test_before_open_returns_false(self):
        # 9:15 前（含 9:14）不抓
        assert is_capture_now(self._dt(9, 14)) is False
        assert is_capture_now(self._dt(0, 0)) is False

    def test_pre_open_call_auction_captures(self):
        # 9:15-9:30 早盘集合竞价，价格会变化，需抓
        assert is_capture_now(self._dt(9, 15)) is True
        assert is_capture_now(self._dt(9, 20)) is True
        assert is_capture_now(self._dt(9, 29)) is True

    def test_morning_session_captures(self):
        # 9:30-11:30 上午连续竞价
        assert is_capture_now(self._dt(9, 30)) is True
        assert is_capture_now(self._dt(10, 0)) is True
        assert is_capture_now(self._dt(11, 29)) is True

    def test_lunch_break_skipped(self):
        # 11:30-13:00 午休时段不抓
        assert is_capture_now(self._dt(11, 30)) is False
        assert is_capture_now(self._dt(12, 0)) is False
        assert is_capture_now(self._dt(12, 59)) is False

    def test_afternoon_session_captures(self):
        # 13:00-15:00 下午 + 收盘集合竞价
        assert is_capture_now(self._dt(13, 0)) is True
        assert is_capture_now(self._dt(14, 50)) is True
        assert is_capture_now(self._dt(14, 59)) is True

    def test_after_close_skipped(self):
        # 15:00 后竞价价格不再变化，不抓
        assert is_capture_now(self._dt(15, 0)) is False
        assert is_capture_now(self._dt(15, 30)) is False
        assert is_capture_now(self._dt(23, 0)) is False

    def test_hk_session_by_symbol(self):
        """港股交易时段按标的判断，A 股收盘后仍抓港股。"""
        assert is_capture_now(self._dt(11, 45), ["02513.HK"]) is True
        assert is_capture_now(self._dt(12, 30), ["02513.HK"]) is False
        assert is_capture_now(self._dt(15, 30), ["02513.HK"]) is True
        assert is_capture_now(self._dt(16, 0), ["02513.HK"]) is False
        # 同一时刻只有 A 股标的则仍按 A 股时段跳过
        assert is_capture_now(self._dt(15, 30), ["600000.SH"]) is False


    def test_us_session_by_symbol(self):
        """美股按美东 24x5 判断：北京时间午夜后仍抓，周末按美东收市判断。"""
        # 北京 2026-12-23 03:00（周三）= 美东 12-22 14:00（周二盘中）
        assert is_capture_now(datetime(2026, 12, 23, 3, 0), ["NVDA.US"]) is True
        # 北京 12-26 08:00（周六）= 美东 12-25 19:00（周五盘后）→ 抓
        assert is_capture_now(datetime(2026, 12, 26, 8, 0), ["NVDA.US"]) is True
        # 北京 12-26 09:00（周六）= 美东 12-25 20:00（周末休市）→ 不抓
        assert is_capture_now(datetime(2026, 12, 26, 9, 0), ["NVDA.US"]) is False
        # 北京 12-28 08:00（周一）= 美东 12-27 19:00（周日未开夜盘）→ 不抓
        assert is_capture_now(datetime(2026, 12, 28, 8, 0), ["NVDA.US"]) is False
        # 北京 12-28 09:00（周一）= 美东 12-27 20:00（周日夜盘开市）→ 抓
        assert is_capture_now(datetime(2026, 12, 28, 9, 0), ["NVDA.US"]) is True

    def test_symbol_capture_filters_mixed_batch(self):
        """混批时按 symbol 所属市场逐票判断，已收盘市场不再抓（不过期快照落盘）。"""
        # 北京 2026-12-23 22:00 周三 = 美东 09:00 盘中：只有美股该抓
        t = datetime(2026, 12, 23, 22, 0)
        assert is_symbol_capture_now("NVDA.US", t) is True
        assert is_symbol_capture_now("300308.SZ", t) is False
        assert is_symbol_capture_now("02513.HK", t) is False
        # 北京 2026-12-23 10:30 = A股上午盘、港股上午盘，美股也处夜盘（24x5）
        t2 = datetime(2026, 12, 23, 10, 30)
        assert is_symbol_capture_now("300308.SZ", t2) is True
        assert is_symbol_capture_now("02513.HK", t2) is True
        assert is_symbol_capture_now("NVDA.US", t2) is True
        # 北京 2026-12-23 09:00 A股集合竞价前不抓（抓取从 09:15 开始）
        t3 = datetime(2026, 12, 23, 9, 0)
        assert is_symbol_capture_now("300308.SZ", t3) is False
        assert is_symbol_capture_now("02513.HK", t3) is False
        # 北京 2026-12-26 10:00 周六：A股/港股不抓（美股取决于美东周五盘后时刻，略）
        t4 = datetime(2026, 12, 26, 10, 0)
        assert is_symbol_capture_now("300308.SZ", t4) is False
        assert is_symbol_capture_now("02513.HK", t4) is False

    def test_us_session_handles_dst(self):
        """夏令时美东 20:00 = 北京次日 08:00（冬令时是 09:00）。"""
        # 2026-07-11 周六 07:00 北京 = 美东 07-10 19:00（周五盘后）→ 抓
        assert is_capture_now(datetime(2026, 7, 11, 7, 0), ["NVDA.US"]) is True
        # 2026-07-11 周六 08:00 北京 = 美东 07-10 20:00（周末休市）→ 不抓
        assert is_capture_now(datetime(2026, 7, 11, 8, 0), ["NVDA.US"]) is False


class TestCircuitBreaker:
    def test_success_resets_fails(self):
        b = CircuitBreaker(threshold=3, cooldown_sec=60)
        b.mark_fail("sina")
        b.mark_fail("sina")
        b.mark_success("sina")
        # 成功清零后需重新累 3 次才熔断
        assert not b.mark_fail("sina")

    def test_triggers_break_on_threshold(self):
        b = CircuitBreaker(threshold=3, cooldown_sec=60)
        assert not b.mark_fail("sina")
        assert not b.mark_fail("sina")
        assert b.mark_fail("sina")  # 第 3 次触发熔断
        assert b.is_broken("sina")

    def test_other_source_unaffected(self):
        b = CircuitBreaker(threshold=3, cooldown_sec=60)
        for _ in range(3):
            b.mark_fail("sina")
        assert not b.is_broken("tencent")

    def test_cooldown_releases(self):
        b = CircuitBreaker(threshold=1, cooldown_sec=0)  # 0 秒即立刻释放
        b.mark_fail("sina")
        # cooldown=0 时下次 is_broken 应认为已过冷却期
        # 留出极小时间让 epoch 推进
        time.sleep(0.01)
        assert not b.is_broken("sina")


class TestSymbolCollector:
    def test_collect_dedupes(self):
        c = SymbolCollector()
        c.register(lambda: ["600000.SH", "000001.SZ"])
        c.register(lambda: ["600000.SH", "300750.SZ"])
        out = c.collect()
        assert out == ["600000.SH", "000001.SZ", "300750.SZ"]

    def test_collect_uppercase_and_skip_empty(self):
        c = SymbolCollector()
        c.register(lambda: ["600000.sh", "", "  000001.SZ  "])
        out = c.collect()
        assert out == ["600000.SH", "000001.SZ"]

    def test_failed_fetcher_isolated(self):
        def bad():
            raise RuntimeError("boom")
        c = SymbolCollector()
        c.register(bad)
        c.register(lambda: ["600000.SH"])
        assert c.collect() == ["600000.SH"]

    def test_max_batch_limit(self):
        """超过 50 只标的截断（外部接口保护）。"""
        c = SymbolCollector()
        c.register(lambda: [f"{i:06d}.SH" for i in range(100)])
        assert len(c.collect()) == 50


class TestSchedulerSingleton:
    def test_get_instance_returns_same(self):
        a = FreeRealtimeScheduler.get_instance()
        b = FreeRealtimeScheduler.get_instance()
        assert a is b

    def test_status_returns_dict(self):
        s = FreeRealtimeScheduler.get_instance()
        st = s.status()
        assert isinstance(st, dict)
        assert "running" in st and "enabled" in st and "breaker_stats" in st

    def test_start_when_disabled_returns_error(self, monkeypatch):
        s = FreeRealtimeScheduler.get_instance()
        # 只 mock 读取值，不写真实 preferences.json（历史 bug：跑测试把
        # 用户已开启的 free_realtime_enabled 关掉，导致调度器重启后不启动）。
        from app.services.free_realtime import config as fr_config

        monkeypatch.setattr(fr_config, "get_global_enabled", lambda: False)
        result = s.start()
        assert result["ok"] is False


class TestSymbolCollectorFairQuota:
    """标的保底配额：超 50 只时按模块 round-robin，最后注册的模块不被截断。"""

    def test_last_fetcher_kept_when_over_limit(self):
        c = SymbolCollector()
        # 第一个模块 100 只，超买超卖（最后注册）5 只
        c.register(lambda: [f"{i:06d}.SH" for i in range(100)])
        c.register(lambda: [f"00{i:04d}.SZ" for i in range(5)])
        out = c.collect()
        assert len(out) == 50
        # 最后注册的 5 只全部保底进入（旧实现会被前 50 只截断，一只都拿不到）
        for i in range(5):
            assert f"00{i:04d}.SZ" in out

    def test_three_modules_all_represented(self):
        c = SymbolCollector()
        c.register(lambda: [f"p{i:06d}.SH" for i in range(80)])
        c.register(lambda: [f"w{i:06d}.SH" for i in range(80)])
        c.register(lambda: [f"o{i:06d}.SH" for i in range(80)])
        out = c.collect()
        assert len(out) == 50
        # collect() 会统一 upper()，故前缀为大写
        assert any(s.startswith("P") for s in out)
        assert any(s.startswith("W") for s in out)
        assert any(s.startswith("O") for s in out)


class TestIsAuctionNow:
    """集合竞价时段识别（9:15-9:30 / 14:57-15:00，仅交易日）。"""

    def test_morning_auction(self):
        assert is_auction_now(datetime(2026, 12, 21, 9, 20)) is True  # 周一
        assert is_auction_now(datetime(2026, 12, 21, 9, 30)) is False  # 连续竞价起

    def test_closing_auction(self):
        assert is_auction_now(datetime(2026, 12, 21, 14, 58)) is True
        assert is_auction_now(datetime(2026, 12, 21, 15, 0)) is False

    def test_weekend_false(self):
        # 2026-12-20 是周日
        assert is_auction_now(datetime(2026, 12, 20, 9, 20)) is False

    def test_continuous_session_false(self):
        assert is_auction_now(datetime(2026, 12, 21, 10, 30)) is False

    def test_symbol_auction_by_market(self):
        """竞价静默按标的市场: A 股收盘竞价 14:58 时港股仍连续交易; 港股开市前 9:20 静默。"""
        assert is_symbol_auction_now("600000.SH", datetime(2026, 12, 21, 14, 58)) is True
        assert is_symbol_auction_now("00700.HK", datetime(2026, 12, 21, 14, 58)) is False
        assert is_symbol_auction_now("00700.HK", datetime(2026, 12, 21, 9, 20)) is True
        assert is_symbol_auction_now("600000.SH", datetime(2026, 12, 21, 10, 30)) is False
        assert is_symbol_auction_now("00700.HK", datetime(2026, 12, 20, 9, 20)) is False
