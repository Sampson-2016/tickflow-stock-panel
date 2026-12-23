"""Tests for app.services.free_realtime.store."""
from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.data_providers.free_realtime.schemas import FREE_REALTIME_COLUMNS
from app.services.free_realtime.store import RealtimeStore


def _make_row(
    symbol: str = "600000.SH",
    ts_ms: int | None = None,
    last_price: float = 10.0,
) -> dict:
    ts_ms = ts_ms or int(time.time() * 1000)
    return {
        "symbol": symbol,
        "name": "测试",
        "asset_type": "stock",
        "last_price": last_price,
        "open": 9.5,
        "prev_close": 9.8,
        "high": 10.2,
        "low": 9.4,
        "change_pct": 0.0204,
        "volume": 1000.0,
        "amount": 10000.0,
        "bid1_price": 9.99,
        "ask1_price": 10.01,
        "bid1_volume": 50.0,
        "ask1_volume": 60.0,
        "source": "sina",
        "ts_ms": ts_ms,
        "trade_date": date.today(),
    }


def _df(rows: list[dict]) -> pl.DataFrame:
    from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)


class TestRealtimeStore:
    def test_append_and_read_today(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        store.append(_df([_make_row(ts_ms=1_700_000_000_000)]), kind="real")
        df = store.list_today("600000.SH", kind="real")
        assert df.height == 1
        assert df.row(0, named=True)["last_price"] == 10.0

    def test_append_empty_is_noop(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        store.append(pl.DataFrame(schema={
            c: pl.Utf8 for c in FREE_REALTIME_COLUMNS
        }), kind="real")
        assert store.list_today("600000.SH").is_empty()

    def test_unknown_kind_dropped(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        store.append(_df([_make_row()]), kind="invalid")
        assert store.list_today("600000.SH", kind="invalid").is_empty()

    def test_same_minute_overwrites(self, tmp_path: Path):
        """同分钟内 ts_ms 落到同一分钟桶，最后一条覆盖前一条。"""
        store = RealtimeStore(tmp_path)
        base = 1_700_000_000_000  # 整分钟起点
        store.append(_df([_make_row(ts_ms=base, last_price=10.0)]), kind="real")
        store.append(_df([_make_row(ts_ms=base + 30_000, last_price=11.0)]), kind="real")
        df = store.list_today("600000.SH")
        assert df.height == 1
        assert df.row(0, named=True)["last_price"] == 11.0

    def test_different_minutes_append(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        base = 1_700_000_000_000
        store.append(_df([_make_row(ts_ms=base, last_price=10.0)]), kind="real")
        # 同标的不同分钟应作为新点
        store.append(_df([_make_row(ts_ms=base + 90_000, last_price=11.0)]), kind="real")
        df = store.list_today("600000.SH")
        assert df.height == 2

    def test_list_day_merges_disk_and_memory(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        today = date.today()
        base = int(time.time() * 1000)
        # 落盘到磁盘
        store.append(_df([_make_row(ts_ms=base, last_price=10.0)]), kind="real")
        # 再追加内存点（不同分钟）
        store.append(_df([_make_row(ts_ms=base + 90_000, last_price=11.0)]), kind="real")
        df = store.list_day("600000.SH", today)
        assert df.height == 2
        assert df["last_price"].to_list() == [10.0, 11.0]

    def test_prune_old_dirs(self, tmp_path: Path):
        store = RealtimeStore(tmp_path, retention_days=2)
        old_date = date.today() - timedelta(days=10)
        # 手动创建老日期目录 + 占位文件
        d = tmp_path / "user_data" / "free_realtime" / "real" / str(old_date)
        d.mkdir(parents=True)
        (d / "600000.SH.parquet").write_bytes(b"")
        removed = store.prune()
        assert removed >= 1
        assert not d.exists()

    def test_list_day_ignores_memory_rows_of_other_date(self, tmp_path: Path):
        """内存行只并入所属交易日: 回放 18 号时查今日(21 号)不能拿到 18 号内存 tick。"""
        store = RealtimeStore(tmp_path)
        replay_day = date.today() - timedelta(days=3)
        row = _make_row(ts_ms=1_700_000_000_000)
        row["trade_date"] = replay_day
        store.append(_df([row]), kind="mock", defer=True)
        # 查询今日: 内存里的回放日行不得混入(且尚未落盘, 无磁盘可回退)
        today_df = store.list_day("600000.SH", date.today(), kind="mock")
        assert today_df.is_empty()
        assert store.latest_day_with_data("600000.SH", kind="mock", before=date.today()) is None
        # 查询回放日本身: 内存行正常并入
        replay_df = store.list_day("600000.SH", replay_day, kind="mock")
        assert replay_df.height == 1
        assert str(replay_df.row(0, named=True)["trade_date"]) == str(replay_day)

    def test_list_day_merges_memory_with_matching_date_only(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        replay_day = date.today() - timedelta(days=2)
        today = date.today()
        r_old = _make_row(ts_ms=1_700_000_000_000, last_price=10.0)
        r_old["trade_date"] = replay_day
        r_today = _make_row(ts_ms=1_700_000_090_000, last_price=20.0)
        r_today["trade_date"] = today
        store.append(_df([r_old]), kind="mock")
        store.append(_df([r_today]), kind="mock")
        today_df = store.list_day("600000.SH", today, kind="mock")
        assert today_df.height == 1
        assert today_df.row(0, named=True)["last_price"] == 20.0
        replay_df = store.list_day("600000.SH", replay_day, kind="mock")
        assert replay_df.height == 1
        assert replay_df.row(0, named=True)["last_price"] == 10.0

    def test_clear_kind(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        store.append(_df([_make_row()]), kind="mock")
        removed = store.clear_kind("mock")
        assert removed >= 1
        assert store.list_today("600000.SH", kind="mock").is_empty()

    def test_clear_kind_invalid(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        assert store.clear_kind("invalid") == 0

    def test_deferred_append_flushes_in_batch(self, tmp_path: Path):
        """defer 只暂存内存，flush 后一次性落盘，避免每 tick 重写 parquet。"""
        store = RealtimeStore(tmp_path)
        base = 1_700_000_000_000
        row1 = _make_row(ts_ms=base, last_price=10.0)
        row2 = _make_row(ts_ms=base + 90_000, last_price=11.0)
        store.append(_df([row1]), kind="mock", defer=True)
        store.append(_df([row2]), kind="mock", defer=True)
        path = tmp_path / "user_data" / "free_realtime" / "mock" / str(row1["trade_date"]) / "600000.SH.parquet"
        assert not path.exists()
        assert store.list_today("600000.SH", kind="mock").height == 2
        store.flush("mock")
        assert path.exists()
        df = store.list_day("600000.SH", row1["trade_date"], kind="mock")
        assert df.height == 2
        assert df["last_price"].to_list() == [10.0, 11.0]

    def test_deferred_clear_discards_pending(self, tmp_path: Path):
        store = RealtimeStore(tmp_path)
        row = _make_row(ts_ms=1_700_000_000_000)
        store.append(_df([row]), kind="mock", defer=True)
        store.clear_kind("mock")
        store.flush("mock")
        path = tmp_path / "user_data" / "free_realtime" / "mock" / str(row["trade_date"]) / "600000.SH.parquet"
        assert not path.exists()
        assert store.list_today("600000.SH", kind="mock").is_empty()

    def test_mixed_markets_flush_to_own_trade_date_dir(self, tmp_path: Path):
        """同一批含 A 股/美股时，各自按自身 trade_date 落盘，不能用首行日期覆盖全批。"""
        store = RealtimeStore(tmp_path)
        cn_day = date(2026, 12, 23)
        us_day = date(2026, 12, 22)
        cn_row = _make_row(symbol="600000.SH", ts_ms=1_700_000_000_000)
        cn_row["trade_date"] = cn_day
        us_row = _make_row(symbol="NVDA.US", ts_ms=1_700_000_060_000)
        us_row["trade_date"] = us_day
        store.append(_df([cn_row, us_row]), kind="real")
        base = tmp_path / "user_data" / "free_realtime" / "real"
        assert (base / str(cn_day) / "600000.SH.parquet").exists()
        assert (base / str(us_day) / "NVDA.US.parquet").exists()
        assert store.list_day("600000.SH", cn_day).height == 1
        assert store.list_day("NVDA.US", us_day).height == 1

    def test_mock_real_isolation(self, tmp_path: Path):
        """mock 与 real 落盘目录隔离：互不污染。"""
        store = RealtimeStore(tmp_path)
        store.append(_df([_make_row(ts_ms=1, last_price=10.0)]), kind="real")
        store.append(_df([_make_row(ts_ms=1, last_price=20.0)]), kind="mock")
        real_df = store.list_today("600000.SH", kind="real")
        mock_df = store.list_today("600000.SH", kind="mock")
        assert real_df.row(0, named=True)["last_price"] == 10.0
        assert mock_df.row(0, named=True)["last_price"] == 20.0

    def test_latest_day_with_data(self, tmp_path: Path):
        """最近有数据交易日: 用于 /intraday 当日无数据时回退 (mock 回放日≠今日)。"""
        store = RealtimeStore(tmp_path)
        today = date.today()
        # 无任何数据
        assert store.latest_day_with_data("600000.SH", kind="mock") is None
        # 回放日 = 今天-2 落盘 (trade_date 字段决定目录)
        replay_day = today - timedelta(days=2)
        row = _make_row(ts_ms=1_700_000_000_000)
        row["trade_date"] = replay_day
        store.append(_df([row]), kind="mock")
        # 今日无数据 → 回退找到回放日
        assert store.latest_day_with_data("600000.SH", kind="mock", before=today) == replay_day
        # 内存清空后 (模拟后端重启) 仍能从磁盘找到
        store._buffers["mock"].clear()
        assert store.latest_day_with_data("600000.SH", kind="mock", before=today) == replay_day
        # real 目录隔离: mock 数据不影响 real 查询
        assert store.latest_day_with_data("600000.SH", kind="real", before=today) is None
        # 未来日期目录不参与回退
        future_dir = tmp_path / "user_data" / "free_realtime" / "mock" / str(today + timedelta(days=1))
        future_dir.mkdir(parents=True)
        (future_dir / "600000.SH.parquet").write_bytes(b"")
        assert store.latest_day_with_data("600000.SH", kind="mock", before=today) == replay_day
