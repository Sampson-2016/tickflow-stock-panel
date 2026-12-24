"""instruments 同步的多市场保护测试。"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.services import instrument_sync


def _provider_rows(symbols: list[str], market: str, exchange: str) -> list[dict]:
    return [
        {
            "symbol": s,
            "name": s,
            "code": s.split(".")[0],
            "exchange": exchange,
            "region": "",
            "type": "stock",
            "market": market,
        }
        for s in symbols
    ]


def _existing_file(tmp_path):
    out = tmp_path / "instruments"
    out.mkdir()
    pl.DataFrame([
        {"symbol": "NVDA.US", "name": "英伟达", "code": "NVDA", "market": "us", "as_of": date(2026, 1, 1)},
        {"symbol": "00700.HK", "name": "腾讯控股", "code": "00700", "market": "hk", "as_of": date(2026, 1, 1)},
    ]).write_parquet(out / "instruments.parquet")
    return out / "instruments.parquet"


def test_provider_cn_only_preserves_existing_hk_us(tmp_path, monkeypatch):
    path = _existing_file(tmp_path)
    monkeypatch.setattr(
        instrument_sync, "_fetch_instruments_via_provider",
        lambda: _provider_rows(["600000.SH"], "cn", "SH"),
    )
    monkeypatch.setattr(instrument_sync, "_fetch_tickflow_instruments", lambda markets: [])

    instrument_sync.sync_instruments(tmp_path)

    df = pl.read_parquet(path)
    assert set(df["symbol"].to_list()) == {"600000.SH", "NVDA.US", "00700.HK"}


def test_provider_cn_only_fills_missing_markets_from_tickflow(tmp_path, monkeypatch):
    monkeypatch.setattr(
        instrument_sync, "_fetch_instruments_via_provider",
        lambda: _provider_rows(["600000.SH"], "cn", "SH"),
    )
    monkeypatch.setattr(
        instrument_sync, "_fetch_tickflow_instruments",
        lambda markets: _provider_rows(["NVDA.US"], "us", "US") if "us" in markets else [],
    )

    count = instrument_sync.sync_instruments(tmp_path)

    df = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert count == 2
    assert set(df["symbol"].to_list()) == {"600000.SH", "NVDA.US"}
