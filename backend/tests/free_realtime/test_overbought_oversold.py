"""Tests for app.services.free_realtime.overbought_oversold."""
from __future__ import annotations

import time
from datetime import date, timedelta

import polars as pl
import pytest

from app.data_providers.free_realtime.schemas import FREE_REALTIME_COLUMNS
from app.services.free_realtime import config as fr_config
from app.services.free_realtime.overbought_oversold import (
    evaluate,
    is_a_stock_candidate,
)


class FakeRepo:
    """最小化 KlineRepository 替身：仅返回固定的 raw_close 列。"""

    def __init__(self, closes_by_symbol: dict[str, list[float]]) -> None:
        self._closes = closes_by_symbol

    def get_daily(self, symbol, start, end, columns=None):
        del start, end, columns  # 接口要求签名，但 stub 仅用 symbol
        closes = self._closes.get(symbol, [])
        if not closes:
            return pl.DataFrame()
        n = len(closes)
        dates = [date.today() - timedelta(days=n - i) for i in range(n)]
        return pl.DataFrame({
            "symbol": [symbol] * n,
            "date": dates,
            "raw_close": closes,
        })


def _row(symbol, last_price, ts_ms=None):
    ts_ms = ts_ms or int(time.time() * 1000)
    return {
        "symbol": symbol,
        "name": symbol,
        "asset_type": "stock",
        "last_price": last_price,
        "open": last_price,
        "prev_close": last_price,
        "high": last_price,
        "low": last_price,
        "change_pct": 0.0,
        "volume": 0.0,
        "amount": 0.0,
        "bid1_price": 0.0,
        "ask1_price": 0.0,
        "bid1_volume": 0.0,
        "ask1_volume": 0.0,
        "source": "sina",
        "ts_ms": ts_ms,
        "trade_date": date.today(),
    }


def _df(rows):
    from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)


@pytest.fixture(autouse=True)
def _clear_closes_cache():
    """清空日线缓存, 防止 FakeRepo 回收后 id 复用导致跨用例串数据。"""
    from app.services.free_realtime import overbought_oversold as _oo

    _oo._closes_cache.clear()
    yield
    _oo._closes_cache.clear()


@pytest.fixture(autouse=True)
def _enable_module(monkeypatch):
    """强制开启超买超卖模块，避免被默认关闭拦截。"""
    monkeypatch.setattr(
        fr_config, "get_module_enabled", lambda mod: mod == "overbought_oversold"
    )
    monkeypatch.setattr(fr_config, "list_disabled_symbols", lambda mod: [])
    monkeypatch.setattr(fr_config, "get_overbought_pct", lambda: 5.0)
    monkeypatch.setattr(fr_config, "get_oversold_pct", lambda: 5.0)


class TestIsAStockCandidate:
    def test_stock_passes(self):
        assert is_a_stock_candidate("600000.SH")
        assert is_a_stock_candidate("000001.SZ")
        assert is_a_stock_candidate("688981.SH")

    def test_etf_fails(self):
        # ETF 资产类型不为 stock
        assert not is_a_stock_candidate("510300.SH")
        assert not is_a_stock_candidate("159915.SZ")

    def test_bad_format(self):
        assert not is_a_stock_candidate("600000")


class TestEvaluate:
    def test_overbought_triggers(self):
        """last_price 远高于 ma5 触发超买。"""
        # 4 个交易日 raw_close=10，今日 last_price=12 → ma5=(10*4+12)/5=10.4，偏离 +15.4%
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("600000.SH", 12.0)])
        sigs = evaluate(df, repo)
        assert len(sigs) == 1
        assert sigs[0].direction == "overbought"
        assert sigs[0].ma5 == pytest.approx(10.4)

    def test_oversold_triggers(self):
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("600000.SH", 8.0)])
        sigs = evaluate(df, repo)
        assert len(sigs) == 1
        assert sigs[0].direction == "oversold"

    def test_within_band_no_signal(self):
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("600000.SH", 10.1)])  # 偏离 +0.4%
        assert evaluate(df, repo) == []

    def test_insufficient_history_skipped(self):
        """少于 4 个交易日 raw_close 时跳过。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0]})  # 仅 3 日
        df = _df([_row("600000.SH", 100.0)])
        assert evaluate(df, repo) == []

    def test_etf_excluded(self):
        repo = FakeRepo({"510300.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("510300.SH", 100.0)])
        assert evaluate(df, repo) == []

    def test_disabled_symbol_skipped(self, monkeypatch):
        monkeypatch.setattr(
            fr_config, "list_disabled_symbols",
            lambda mod: ["600000.SH"] if mod == "overbought_oversold" else [],
        )
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("600000.SH", 100.0)])
        assert evaluate(df, repo) == []

    def test_overbought_list_stopped_symbol_skipped(self, monkeypatch):
        """清单中 enabled=False 的标的，即使随统一行情广播流入也不评估。

        复现用户场景: 超买超卖页停止中际旭创，持仓T页开启同一标的，
        mock/real 广播 df 含该标的 → 超买超卖模块必须跳过，不得推送。
        """
        monkeypatch.setattr(
            fr_config, "list_overbought_symbols",
            lambda: [{
                "symbol": "300308.SZ", "name": "中际旭创", "enabled": False,
                "overbought_pct": None, "oversold_pct": None,
            }],
        )
        repo = FakeRepo({
            "300308.SZ": [10.0, 10.0, 10.0, 10.0],
            "600000.SH": [10.0, 10.0, 10.0, 10.0],
        })
        # last_price=100 → 偏离远超阈值，若不过滤必然触发信号
        df = _df([_row("300308.SZ", 100.0), _row("600000.SH", 12.0)])
        sigs = evaluate(df, repo)
        # 中际旭创被跳过；清单外的 600000.SH（持仓T 流入）用全局默认阈值正常评估
        assert [s.symbol for s in sigs] == ["600000.SH"]

    def test_overbought_list_enabled_symbol_still_evaluated(self, monkeypatch):
        """清单中 enabled=True 的标的阈值评估行为不受影响。"""
        monkeypatch.setattr(
            fr_config, "list_overbought_symbols",
            lambda: [{
                "symbol": "300308.SZ", "name": "中际旭创", "enabled": True,
                "overbought_pct": 3.0, "oversold_pct": None,
            }],
        )
        repo = FakeRepo({"300308.SZ": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("300308.SZ", 10.2)])  # ma5=(40+10.2)/5=10.04, 偏离 +1.59% < 3% 不触发
        assert evaluate(df, repo) == []
        df2 = _df([_row("300308.SZ", 10.6)])  # ma5=(40+10.6)/5=10.12, 偏离 +4.74% ≥ 3% 触发
        sigs = evaluate(df2, repo)
        assert [s.symbol for s in sigs] == ["300308.SZ"]
        assert sigs[0].threshold_pct == pytest.approx(3.0)

    def test_module_disabled_returns_empty(self, monkeypatch):
        monkeypatch.setattr(fr_config, "get_module_enabled", lambda mod: False)
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        df = _df([_row("600000.SH", 100.0)])
        assert evaluate(df, repo) == []

    def test_empty_df(self):
        repo = FakeRepo({})
        assert evaluate(pl.DataFrame(), repo) == []

    def test_replay_date_uses_history_before_replay_day_only(self):
        """mock 回放 18 号: 最近 4 日收盘只能用 18 号之前的日线。"""
        from datetime import datetime as _datetime

        from app.markets import CN_TZ
        from app.services.free_realtime import overbought_oversold as oo

        class DatedRepo:
            def __init__(self):
                self.calls = []

            def get_daily(self, symbol, start, end, columns=None):
                self.calls.append((start, end))
                dates = [
                    date(2026, 12, 14), date(2026, 12, 15),
                    date(2026, 12, 16), date(2026, 12, 17),
                    date(2026, 12, 18), date(2026, 12, 21),
                ]
                # 14~17 为 10；18/21 是未来日线，权重不同以便识别是否误用
                closes = [10.0, 10.0, 10.0, 10.0, 50.0, 90.0]
                return pl.DataFrame({
                    "symbol": [symbol] * len(dates),
                    "date": dates,
                    "raw_close": closes,
                })

        oo._closes_cache.clear()
        repo = DatedRepo()
        ts_18 = int(_datetime(2026, 12, 18, 10, 0, tzinfo=CN_TZ).timestamp() * 1000)
        row = _row("600000.SH", 12.0, ts_ms=ts_18)
        row["prev_close"] = 10.0
        sigs = evaluate(_df([row]), repo)
        assert len(sigs) == 1
        # MA5 = (10*4 + 12) / 5 = 10.4；若误用 18/21 的 50/90 会显著偏离
        assert sigs[0].ma5 == pytest.approx(10.4)
        assert repo.calls == [(date(2026, 12, 2), date(2026, 12, 17))]


class TestLoadRecentClosesCache:
    """_closes_cache TTL 修复回归：日K盘中被更新后，过期缓存必须重读新数据。"""

    def test_stale_cache_invalidated_after_ttl(self):
        from datetime import date as _date
        from datetime import datetime as _datetime

        from app.markets import CN_TZ
        from app.services.free_realtime import overbought_oversold as oo

        class MultiDateRepo:
            """两次 get_daily 返回不同收盘序列，模拟盘中日K被同步更新。"""

            def __init__(self):
                self.calls = 0

            def get_daily(self, symbol, start, end, columns=None):
                self.calls += 1
                closes = [10.0, 10.0, 10.0, 10.0] if self.calls == 1 else [20.0, 20.0, 20.0, 20.0]
                n = len(closes)
                dates = [_date.today() - timedelta(days=n - i) for i in range(n)]
                return pl.DataFrame({"symbol": [symbol] * n, "date": dates, "raw_close": closes})

        repo = MultiDateRepo()
        first = oo._load_recent_closes(repo, "600000.SH", 4)
        assert first == [10.0, 10.0, 10.0, 10.0]
        # 不动时间 → TTL 内命中缓存，不回源
        assert oo._load_recent_closes(repo, "600000.SH", 4) == first
        assert repo.calls == 1
        # 把缓存时间戳回拨超过 TTL（10 分钟）→ 下次调用回源读到新日K
        key = (id(repo), "600000.SH")
        old = oo._closes_cache[key]
        oo._closes_cache[key] = (old[0], old[1], old[2], _datetime.now(CN_TZ).timestamp() - 601)
        second = oo._load_recent_closes(repo, "600000.SH", 4)
        assert second == [20.0, 20.0, 20.0, 20.0], "TTL 过期后必须重读更新后的日K"
        assert repo.calls == 2


class TestEvaluateFreshnessAndXdxr:
    """报价新鲜度 + 除权检测（盘中问题修复）。"""

    def test_stale_quote_skipped(self):
        """超过 max_quote_age_sec 的旧报价跳过，不产生信号。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        now = int(time.time() * 1000)
        stale = now - 200_000  # 200 秒前
        df = _df([_row("600000.SH", 12.0, ts_ms=stale)])
        # 不校验时能触发
        assert len(evaluate(df, repo, max_quote_age_sec=None)) == 1
        # 校验后（阈值 180s）被跳过
        assert evaluate(df, repo, max_quote_age_sec=180, now_ms=now) == []

    def test_future_quote_skipped(self):
        """时间戳指向未来（虚拟时钟/漂移）跳过。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        now = int(time.time() * 1000)
        df = _df([_row("600000.SH", 12.0, ts_ms=now + 60_000)])
        assert evaluate(df, repo, max_quote_age_sec=180, now_ms=now) == []

    def test_fresh_quote_passes(self):
        """新鲜报价正常评估。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        now = int(time.time() * 1000)
        df = _df([_row("600000.SH", 12.0, ts_ms=now - 5_000)])
        assert len(evaluate(df, repo, max_quote_age_sec=180, now_ms=now)) == 1

    def test_xdxr_symbol_skipped(self):
        """除权：prev_close 与日K未复权收盘差异 > 20% → 跳过。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        row = _row("600000.SH", 12.0)
        row["prev_close"] = 5.0  # 昨收 5 vs 日K最近 10 → 差异 50%，疑似除权
        df = _df([row])
        assert evaluate(df, repo) == []

    def test_normal_prev_close_passes(self):
        """prev_close 与日K一致时不受除权检测影响。"""
        repo = FakeRepo({"600000.SH": [10.0, 10.0, 10.0, 10.0]})
        row = _row("600000.SH", 12.0)
        row["prev_close"] = 10.0
        df = _df([row])
        assert len(evaluate(df, repo)) == 1


class TestBusinessDayTolerance:
    """长假日K容差用工作日计算，修复长假后信号静默。"""

    def test_business_days_between(self):
        from app.services.free_realtime.overbought_oversold import (
            _business_days_between,
        )

        # 周五 → 下周一：区间 (start, end] 只含周一 1 个工作日（周末不算）
        assert _business_days_between(date(2026, 12, 18), date(2026, 12, 21)) == 1
        # 周一 → 下周一：5 个工作日（周二~周五 + 下周一）
        assert _business_days_between(date(2026, 12, 21), date(2026, 12, 28)) == 5
        # end <= start → 0
        assert _business_days_between(date(2026, 12, 21), date(2026, 12, 21)) == 0

    def test_long_holiday_close_not_stale(self, monkeypatch):
        """国庆长假：最近收盘日距今 8 自然日但仅 4 工作日 → 不跳过。"""
        from app.services.free_realtime import overbought_oversold as oo

        class HolidayRepo:
            def get_daily(self, symbol, start, end, columns=None):
                # 最近收盘日 = 今天 - 8 自然日（含周末，落在工作日范围内）
                last = date.today() - timedelta(days=8)
                # 保证 last 是工作日
                while last.weekday() >= 5:
                    last -= timedelta(days=1)
                dates = [last - timedelta(days=i) for i in range(3, -1, -1)]
                return pl.DataFrame({
                    "symbol": [symbol] * 4,
                    "date": dates,
                    "raw_close": [10.0] * 4,
                })

        oo._closes_cache.clear()
        closes = oo._load_recent_closes(HolidayRepo(), "600000.SH", 4)
        assert len(closes) == 4, "长假后日K不应被判为陈旧"
        oo._closes_cache.clear()


class TestRawCloseFallback:
    """服务器分区 parquet 缺 raw_close 列(null 填充)时,MSSD 不退回陈旧窗口。

    用户实测 bug: 前端日K图(读 close/前复权)有 12-18 数据,但飞书推送 MA5
    却用 12-07~12-10 的收盘价 → 评估器读到 raw_close=null 被静默过滤,
    退回到了更早的 4 日窗口。修复: raw_close 缺失时回退同日 close。
    """

    def test_null_raw_close_falls_back_to_close(self):
        from app.services.free_realtime import overbought_oversold as oo

        class PartialRawRepo:
            """最近 4 天 raw_close 为 null,close 有值(模拟旧分区缺列)。"""

            def get_daily(self, symbol, start, end, columns=None):
                dates = [date.today() - timedelta(days=i) for i in range(8, 0, -1)]
                # 前 4 天正常,最近 4 天 raw_close=null
                raw = [400.0, 401.0, 402.0, 403.0, None, None, None, None]
                close = [400.0, 401.0, 402.0, 403.0, 410.0, 411.0, 412.0, 413.0]
                return pl.DataFrame({
                    "symbol": [symbol] * 8, "date": dates,
                    "raw_close": raw, "close": close,
                })

        oo._closes_cache.clear()
        got = oo._load_recent_closes(PartialRawRepo(), "600000.SH", 4)
        oo._closes_cache.clear()
        # 必须拿到最近 4 天的 close(前复权),而不是退回 402/403/... 的旧窗口
        assert got == [410.0, 411.0, 412.0, 413.0], got

    def test_no_close_column_still_works(self):
        """老 stub/无 close 列:仅过滤 null,行为不变(向后兼容)。"""
        from app.services.free_realtime import overbought_oversold as oo

        class RawOnlyRepo:
            def get_daily(self, symbol, start, end, columns=None):
                dates = [date.today() - timedelta(days=i) for i in range(4, 0, -1)]
                return pl.DataFrame({
                    "symbol": [symbol] * 4, "date": dates,
                    "raw_close": [10.0, 11.0, 12.0, 13.0],
                })

        oo._closes_cache.clear()
        got = oo._load_recent_closes(RawOnlyRepo(), "600000.SH", 4)
        oo._closes_cache.clear()
        assert got == [10.0, 11.0, 12.0, 13.0]

    def test_zero_raw_close_falls_back_to_close(self):
        """raw_close=0(脏数据)也回退 close。"""
        from app.services.free_realtime import overbought_oversold as oo

        class ZeroRawRepo:
            def get_daily(self, symbol, start, end, columns=None):
                dates = [date.today() - timedelta(days=i) for i in range(4, 0, -1)]
                return pl.DataFrame({
                    "symbol": [symbol] * 4, "date": dates,
                    "raw_close": [0.0, 0.0, 0.0, 0.0],
                    "close": [20.0, 21.0, 22.0, 23.0],
                })

        oo._closes_cache.clear()
        got = oo._load_recent_closes(ZeroRawRepo(), "600000.SH", 4)
        oo._closes_cache.clear()
        assert got == [20.0, 21.0, 22.0, 23.0]


class TestCacheSliceConsistency:
    """缓存命中与回源必须给出同一 MA5 基准。

    历史 bug: 回源用 closes[-n:](最近4日), 缓存命中却用 cached[1][:n](最旧4日),
    导致同一进程第2次评估 MA5 从 443.74 突降到 418.04。
    """

    def test_direct_load_recent_closes_repeat(self):
        from app.services.free_realtime import overbought_oversold as oo

        class MultiDayRepo:
            def get_daily(self, symbol, start, end, columns=None):
                ds = [date.today() - timedelta(days=i) for i in range(8, 0, -1)]
                closes = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0]
                return pl.DataFrame({
                    "symbol": [symbol] * 8, "date": ds,
                    "raw_close": closes, "close": closes,
                })

        repo = MultiDayRepo()
        oo._closes_cache.clear()
        first = oo._load_recent_closes(repo, "600000.SH", 4)
        second = oo._load_recent_closes(repo, "600000.SH", 4)  # 缓存命中
        oo._closes_cache.clear()
        assert first == [104.0, 105.0, 106.0, 107.0]
        assert second == first, "缓存命中应返回相同的最近4日"
