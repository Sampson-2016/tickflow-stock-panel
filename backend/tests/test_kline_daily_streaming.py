"""日 K 流式落盘测试 — on_segment 分段 flush 与全量返回契约等值。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl

from app.services import kline_sync


def _daily_frame() -> pl.DataFrame:
    return pl.DataFrame({
        "date": [date(2026, 12, 1), date(2026, 12, 2)],
        "open": [1.0, 2.0],
        "high": [1.5, 2.5],
        "low": [0.5, 1.5],
        "close": [1.2, 2.2],
        "volume": [100.0, 200.0],
        "amount": [120.0, 440.0],
    })


class _FakeKlines:
    def __init__(self, fail_symbols: tuple[str, ...] = ()) -> None:
        self.fail_symbols = set(fail_symbols)

    def batch(self, chunk, **kwargs):
        if any(s in self.fail_symbols for s in chunk):
            raise RuntimeError("simulated network error")
        return {s: _daily_frame() for s in chunk}


def _patch_client(monkeypatch, fail_symbols: tuple[str, ...] = ()) -> None:
    monkeypatch.setattr(kline_sync, "get_client", lambda: SimpleNamespace(klines=_FakeKlines(fail_symbols)))


def _sorted(df: pl.DataFrame) -> pl.DataFrame:
    return df.sort(["symbol", "date"])


def test_stream_segment_matches_full_result(monkeypatch):
    """流式分段结果与原来的全量 concat 结果完全一致，且按 segment_chunks 分段回调。"""
    _patch_client(monkeypatch)
    symbols = [f"{600000 + i}.SH" for i in range(10)]

    full = kline_sync.sync_daily_batch(symbols, batch_size=2, rpm=0)

    segments: list[pl.DataFrame] = []
    ret = kline_sync.sync_daily_batch(
        symbols, batch_size=2, rpm=0,
        on_segment=segments.append, segment_chunks=2,
    )
    # 5 chunks / flush_size=2 → 2 + 2 + 1 = 3 次回调
    assert len(segments) == 3
    assert [df.height for df in segments] == [8, 8, 4]
    assert ret.is_empty()
    assert _sorted(pl.concat(segments, how="diagonal_relaxed")).equals(_sorted(full))


def test_stream_failed_chunks_reported_and_success_persisted(monkeypatch):
    """失败分块通过 failed_out 透传，成功分块仍逐段落盘，不静默吞掉。"""
    _patch_client(monkeypatch, fail_symbols=("600002.SH",))
    symbols = [f"{600000 + i}.SH" for i in range(10)]

    failed: list[str] = []
    segments: list[pl.DataFrame] = []
    kline_sync.sync_daily_batch(
        symbols, batch_size=2, rpm=0,
        failed_out=failed, on_segment=segments.append, segment_chunks=2,
    )
    assert set(failed) == {"600002.SH", "600003.SH"}
    assert sum(df.height for df in segments) == 16  # 8 只成功标的 × 2 天


def test_sync_and_persist_daily_batch_streaming(monkeypatch, tmp_path):
    """全市场落盘路径分段调用 append_daily，返回总行数，不缓存全量结果。"""
    _patch_client(monkeypatch)
    monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "tickflow")
    monkeypatch.setattr(kline_sync, "resolve_limit", lambda *a, **kw: SimpleNamespace(batch=2, rpm=0))

    written: list[pl.DataFrame] = []
    repo = SimpleNamespace(
        append_daily=written.append,
        store=SimpleNamespace(data_dir=tmp_path),
        db=SimpleNamespace(execute=lambda sql: None),
    )
    capset = SimpleNamespace(has=lambda cap: True)
    symbols = [f"{600000 + i}.SH" for i in range(22)]

    rows = kline_sync.sync_and_persist_daily_batch(
        symbols, repo, capset,
        start_date=datetime(2026, 12, 1), end_date=datetime(2026, 12, 3),
    )
    # 22 标的 / batch=2 → 11 chunks; segment_chunks=5 → 5 + 5 + 1 = 3 次落盘
    assert rows == 44
    assert len(written) == 3
    assert [df.height for df in written] == [20, 20, 4]
    assert sum(df.height for df in written) == rows
