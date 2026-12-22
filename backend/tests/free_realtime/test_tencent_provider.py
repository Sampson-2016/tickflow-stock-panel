"""Tests for app.data_providers.free_realtime.tencent.TencentProvider."""
from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from app.data_providers.free_realtime.tencent import TencentProvider

def _tencent_sample(
    last: str = "10.450",
    volume: str = "123456",
    high: str = "10.600",
    low: str = "10.300",
    amount_wan: str = "12900",
) -> str:
    # 88 字段 A 股响应（与腾讯 qt.gtimg.cn 实测布局一致）
    f = ["0"] * 88
    f[0] = "51"
    f[1] = "浦发银行"
    f[2] = "600000"
    f[3], f[4], f[5] = last, "10.400", "10.500"
    f[6], f[7], f[8] = volume, "0", "0"
    bids = [("10.450", "200"), ("10.440", "300"), ("10.430", "400"), ("10.420", "500"), ("10.410", "600")]
    asks = [("10.460", "700"), ("10.470", "800"), ("10.480", "900"), ("10.490", "1000"), ("10.500", "1100")]
    for i, (price, vol) in enumerate(bids):
        f[9 + i * 2] = price
        f[10 + i * 2] = vol
    for i, (price, vol) in enumerate(asks):
        f[19 + i * 2] = price
        f[20 + i * 2] = vol
    f[30] = "20240102150000"
    f[31], f[32] = "0.050", "0.48"
    f[33], f[34] = high, low
    f[35] = f"{last}/{volume}/129000000"
    f[36], f[37] = volume, amount_wan
    f[57] = amount_wan
    return 'v_sh600000="' + "~".join(f) + '";'


_TENCENT_SAMPLE = _tencent_sample()


def _mock_resp(text: str) -> MagicMock:
    resp = MagicMock()
    resp.text = text
    resp.encoding = "gbk"
    return resp


class TestTencentProvider:
    def test_name(self):
        assert TencentProvider().name == "tencent"

    def test_default_timeout_3s(self):
        provider = TencentProvider()
        assert provider._timeout == 3.0

    def test_get_realtime_normal(self):
        mock_client = MagicMock()
        mock_client.get.return_value = _mock_resp(_TENCENT_SAMPLE)
        provider = TencentProvider(client=mock_client)
        df = provider.get_realtime(["600000.SH"])
        assert df.height == 1
        row = df.row(0, named=True)
        assert row["symbol"] == "600000.SH"
        assert row["last_price"] == pytest.approx(10.45)
        assert row["volume"] == pytest.approx(123456.0)  # 手，不转换
        assert row["high"] == pytest.approx(10.60)
        assert row["low"] == pytest.approx(10.30)
        assert row["amount"] == pytest.approx(129_000_000.0)
        assert row["source"] == "tencent"

    def test_url_contains_tencent_keys(self):
        mock_client = MagicMock()
        mock_client.get.return_value = _mock_resp(_TENCENT_SAMPLE)
        provider = TencentProvider(client=mock_client)
        provider.get_realtime(["600000.SH", "000001.SZ"])
        url = mock_client.get.call_args[0][0]
        assert "sh600000" in url
        assert "sz000001" in url

    def test_empty_symbols_returns_empty(self):
        provider = TencentProvider(client=MagicMock())
        assert provider.get_realtime([]).is_empty()

    def test_http_error_returns_empty(self):
        mock_client = MagicMock()
        mock_client.get.side_effect = httpx.ConnectError("timeout")
        provider = TencentProvider(client=mock_client)
        assert provider.get_realtime(["600000.SH"]).is_empty()

    def test_timeout_error_returns_empty(self):
        mock_client = MagicMock()
        mock_client.get.side_effect = httpx.ReadTimeout("3s")
        provider = TencentProvider(client=mock_client)
        assert provider.get_realtime(["600000.SH"]).is_empty()
