"""Tests for app.data_providers.free_realtime.normalizer.

P0 重点：单位转换口径断言（避免百分数/小数、股/手混用）:
  - 新浪 volume 是"股"，/100 转"手"
  - 东财价格字段是"分"，/100 转"元"
  - 东财 f170 涨跌幅是百分数，/100 转小数制
  - 新浪/腾讯 change_pct 自算且为小数制
  - 新浪卖1量在索引20（不是22），日期在30（不是29）
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from app.data_providers.free_realtime.normalizer import (
    normalize_eastmoney,
    normalize_eastmoney_hk,
    normalize_sina,
    normalize_tencent,
    project_symbol_to_eastmoney_secid,
    project_symbol_to_sina_key,
    project_symbol_to_tencent_key,
    sina_key_to_symbol,
)
from app.data_providers.free_realtime.schemas import FREE_REALTIME_COLUMNS
from app.markets import US_TZ

# ── 新浪样本 ────────────────────────────────────────────────
# 33 字段（含五档买卖盘），浦发银行 600000.SH
_SINA_SAMPLE = (
    'var hq_str_sh600000="浦发银行,10.500,10.400,10.450,10.600,10.300,'
    '10.450,10.460,12345600,108000000,'
    '200,10.450,300,10.440,400,10.430,500,10.420,600,10.410,'
    '700,10.470,800,10.480,900,10.490,1000,10.500,1100,10.510,'
    '2024-01-02,15:00:00,00";'
)


class TestNormalizeSina:
    def test_basic_fields(self):
        df = normalize_sina(_SINA_SAMPLE)
        assert df.height == 1
        row = df.row(0, named=True)
        assert row["symbol"] == "600000.SH"
        assert row["name"] == "浦发银行"
        assert row["last_price"] == pytest.approx(10.45)
        assert row["open"] == pytest.approx(10.50)
        assert row["prev_close"] == pytest.approx(10.40)
        assert row["high"] == pytest.approx(10.60)
        assert row["low"] == pytest.approx(10.30)

    def test_volume_shares_to_hands(self):
        """P0: 新浪成交量是"股"，/100 转"手"。"""
        df = normalize_sina(_SINA_SAMPLE)
        row = df.row(0, named=True)
        assert row["volume"] == pytest.approx(123456.0)  # 12345600 股 → 123456 手

    def test_bid_ask_volume_shares_to_hands(self):
        """P0: 新浪买卖量也是"股"，/100 转"手"。买1量=200股→2手, 卖1量=700股→7手。"""
        df = normalize_sina(_SINA_SAMPLE)
        row = df.row(0, named=True)
        assert row["bid1_volume"] == pytest.approx(2.0)    # 200 股 → 2 手
        assert row["ask1_volume"] == pytest.approx(7.0)    # 700 股 → 7 手

    def test_change_pct_decimal(self):
        """P0: change_pct 是小数制（不是百分数）。
        (10.45-10.40)/10.40 = 0.004807... 表示 0.48%。
        """
        df = normalize_sina(_SINA_SAMPLE)
        row = df.row(0, named=True)
        assert row["change_pct"] == pytest.approx((10.45 - 10.40) / 10.40, rel=1e-6)
        # 确保不是百分数 0.48
        assert row["change_pct"] < 0.01

    def test_bid_ask_price(self):
        df = normalize_sina(_SINA_SAMPLE)
        row = df.row(0, named=True)
        assert row["bid1_price"] == pytest.approx(10.45)
        assert row["ask1_price"] == pytest.approx(10.46)

    def test_source_column(self):
        df = normalize_sina(_SINA_SAMPLE)
        assert df.row(0, named=True)["source"] == "sina"

    def test_ts_ms_and_trade_date(self):
        df = normalize_sina(_SINA_SAMPLE)
        row = df.row(0, named=True)
        # 2024-01-02 15:00:00 北京时间
        assert row["trade_date"] is not None
        assert row["ts_ms"] is not None

    def test_skip_zero_price_auction_row(self):
        """新浪盘前集合竞价 last=0 的行不应落库。"""
        zero = _SINA_SAMPLE.replace(",10.450,10.600,10.300,", ",0.000,0.000,0.000,", 1)
        assert normalize_sina(zero).is_empty()

    def test_empty_input(self):
        assert normalize_sina("").is_empty()

    def test_malformed_input(self):
        assert normalize_sina('garbage text').is_empty()

    def test_multiple_symbols(self):
        text = _SINA_SAMPLE + (
            'var hq_str_sz000001="平安银行,12.0,11.8,12.1,12.2,11.9,'
            '12.1,12.11,5000,60000,100,12.1,200,12.0,'
            '300,11.9,400,11.8,500,11.7,'
            '600,12.12,700,12.13,800,12.14,900,12.15,1000,12.16,'
            '2024-01-02,15:00:00,00";'
        )
        df = normalize_sina(text)
        assert df.height == 2
        syms = df["symbol"].to_list()
        assert "600000.SH" in syms
        assert "000001.SZ" in syms

    def test_columns_match_schema(self):
        df = normalize_sina(_SINA_SAMPLE)
        assert df.columns == FREE_REALTIME_COLUMNS


# ── 腾讯样本 ────────────────────────────────────────────────
# 46 字段，浦发银行 600000.SH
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


class TestNormalizeTencent:
    def test_basic_fields(self):
        df = normalize_tencent(_TENCENT_SAMPLE)
        assert df.height == 1
        row = df.row(0, named=True)
        assert row["symbol"] == "600000.SH"
        assert row["name"] == "浦发银行"
        assert row["last_price"] == pytest.approx(10.45)
        assert row["open"] == pytest.approx(10.50)
        assert row["prev_close"] == pytest.approx(10.40)
        assert row["high"] == pytest.approx(10.60)
        assert row["low"] == pytest.approx(10.30)

    def test_volume_already_hands(self):
        """P0: 腾讯成交量已是"手"，不转换。123456 手直接用。"""
        df = normalize_tencent(_TENCENT_SAMPLE)
        row = df.row(0, named=True)
        assert row["volume"] == pytest.approx(123456.0)

    def test_bid_ask_volume_hands(self):
        """腾讯买卖量已是"手"。买1量=200手, 卖1量=700手。"""
        df = normalize_tencent(_TENCENT_SAMPLE)
        row = df.row(0, named=True)
        assert row["bid1_price"] == pytest.approx(10.45)
        assert row["ask1_price"] == pytest.approx(10.46)
        assert row["bid1_volume"] == pytest.approx(200.0)
        assert row["ask1_volume"] == pytest.approx(700.0)

    def test_amount_wan_to_yuan(self):
        """P0: 腾讯成交额字段在索引 37，单位万元，需 *10000 转元。"""
        df = normalize_tencent(_TENCENT_SAMPLE)
        row = df.row(0, named=True)
        assert row["amount"] == pytest.approx(129_000_000.0)

    def test_time_field_parsed(self):
        """时间字段在索引 30（不是 45）。"""
        df = normalize_tencent(_TENCENT_SAMPLE)
        assert df.row(0, named=True)["ts_ms"] is not None

    def test_short_payload_ignored(self):
        short = 'v_sh600000="1~浦发银行~600000~10.45~10.40";'
        assert normalize_tencent(short).is_empty()

    def test_zero_last_price_row_ignored(self):
        zero = _tencent_sample(last="0.000", volume="0", high="0.000", low="0.000", amount_wan="0")
        assert normalize_tencent(zero).is_empty()

    def test_change_pct_decimal(self):
        """P0: change_pct 小数制。"""
        df = normalize_tencent(_TENCENT_SAMPLE)
        row = df.row(0, named=True)
        assert row["change_pct"] == pytest.approx((10.45 - 10.40) / 10.40, rel=1e-6)

    def test_source_column(self):
        df = normalize_tencent(_TENCENT_SAMPLE)
        assert df.row(0, named=True)["source"] == "tencent"

    def test_empty_input(self):
        assert normalize_tencent("").is_empty()

    def test_columns_match_schema(self):
        df = normalize_tencent(_TENCENT_SAMPLE)
        assert df.columns == FREE_REALTIME_COLUMNS


# ── 东财样本 ────────────────────────────────────────────────
_EM_BATCH_SAMPLE = {
    "rc": 0,
    "data": {
        "diff": [
            {
                "f43": 1045, "f44": 1060, "f45": 1030, "f46": 1050,
                "f47": 123456, "f48": 108000000,
                "f57": "600000", "f58": "浦发银行", "f60": 1040,
                "f170": 0.48, "f19": 200, "f20": 1045, "f17": 700, "f18": 1046,
            },
        ]
    },
}
_EM_SECID_MAP = {"1.600000": "600000.SH"}


class TestNormalizeEastmoney:
    def test_price_fen_to_yuan(self):
        """P0: 东财价格字段是"分"，/100 转"元"。
        f43=1045→10.45, f44=1060→10.60, f60=1040→10.40。
        """
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        row = df.row(0, named=True)
        assert row["last_price"] == pytest.approx(10.45)
        assert row["high"] == pytest.approx(10.60)
        assert row["low"] == pytest.approx(10.30)
        assert row["open"] == pytest.approx(10.50)
        assert row["prev_close"] == pytest.approx(10.40)

    def test_change_pct_from_f170(self):
        """P0: 东财 f170 是百分数（0.48=0.48%），/100 转小数制=0.0048。"""
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        row = df.row(0, named=True)
        assert row["change_pct"] == pytest.approx(0.0048)
        # 确保不是百分数 0.48
        assert row["change_pct"] < 0.01

    def test_change_pct_fallback_self_calc(self):
        """f170 缺失时自算小数制。"""
        sample = json.loads(json.dumps(_EM_BATCH_SAMPLE))
        del sample["data"]["diff"][0]["f170"]
        df = normalize_eastmoney(sample, _EM_SECID_MAP)
        row = df.row(0, named=True)
        assert row["change_pct"] == pytest.approx((10.45 - 10.40) / 10.40, rel=1e-6)

    def test_volume_already_hands(self):
        """东财成交量已是"手"。"""
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        row = df.row(0, named=True)
        assert row["volume"] == pytest.approx(123456.0)

    def test_bid_ask_price_fen_to_yuan(self):
        """东财买卖价也是"分"，/100 转"元"。"""
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        row = df.row(0, named=True)
        assert row["bid1_price"] == pytest.approx(10.45)
        assert row["ask1_price"] == pytest.approx(10.46)

    def test_source_column(self):
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        assert df.row(0, named=True)["source"] == "eastmoney"

    def test_symbol_resolved(self):
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        assert df.row(0, named=True)["symbol"] == "600000.SH"

    def test_empty_input(self):
        assert normalize_eastmoney("", _EM_SECID_MAP).is_empty()
        assert normalize_eastmoney({}, _EM_SECID_MAP).is_empty()

    def test_malformed_json(self):
        assert normalize_eastmoney("not json", _EM_SECID_MAP).is_empty()

    def test_single_item_format(self):
        """东财单只返回 data 是单个 dict（非 diff）。"""
        single = {"rc": 0, "data": _EM_BATCH_SAMPLE["data"]["diff"][0]}
        df = normalize_eastmoney(single, _EM_SECID_MAP)
        assert df.height == 1
        assert df.row(0, named=True)["last_price"] == pytest.approx(10.45)

    def test_columns_match_schema(self):
        df = normalize_eastmoney(_EM_BATCH_SAMPLE, _EM_SECID_MAP)
        assert df.columns == FREE_REALTIME_COLUMNS


# ── 符号转换 ────────────────────────────────────────────────
class TestSymbolConversion:
    def test_sina_key_to_symbol_sh(self):
        assert sina_key_to_symbol("sh600000") == "600000.SH"

    def test_sina_key_to_symbol_sz(self):
        assert sina_key_to_symbol("sz000001") == "000001.SZ"

    def test_sina_key_to_symbol_bj(self):
        assert sina_key_to_symbol("bj920344") == "920344.BJ"

    def test_project_symbol_to_sina_key(self):
        assert project_symbol_to_sina_key("600000.SH") == "sh600000"
        assert project_symbol_to_sina_key("000001.SZ") == "sz000001"

    def test_project_symbol_to_eastmoney_secid_sh(self):
        assert project_symbol_to_eastmoney_secid("600000.SH") == "1.600000"

    def test_project_symbol_to_eastmoney_secid_sz(self):
        assert project_symbol_to_eastmoney_secid("000001.SZ") == "0.000001"

    def test_project_symbol_to_eastmoney_secid_bj(self):
        assert project_symbol_to_eastmoney_secid("920344.BJ") == "0.920344"

    def test_project_symbol_to_eastmoney_secid_etf(self):
        # ETF: 510300.SH → 1.510300, 159915.SZ → 0.159915
        assert project_symbol_to_eastmoney_secid("510300.SH") == "1.510300"
        assert project_symbol_to_eastmoney_secid("159915.SZ") == "0.159915"

    def test_hk_symbol_keys(self):
        assert sina_key_to_symbol("rt_hk02513") == "02513.HK"
        assert sina_key_to_symbol("hk02513") == "02513.HK"
        assert project_symbol_to_sina_key("02513.HK") == "rt_hk02513"
        assert project_symbol_to_tencent_key("02513.HK") == "hk02513"
        assert project_symbol_to_eastmoney_secid("02513.HK") == "116.02513"

    def test_us_symbol_keys(self):
        assert sina_key_to_symbol("gb_nvda") == "NVDA.US"
        assert project_symbol_to_sina_key("NVDA.US") == "gb_nvda"


_SINA_HK_SAMPLE = (
    'var hq_str_rt_hk02513="Z.AI,智谱,524.000,510.000,562.500,522.500,'
    '555.500,45.500,8.922,555.000,555.500,7373623371.210,13482258,'
    '0.000,0.000,2980.000,116.100,2026/12/21,15:24:47,30|3,N|Y|Y,'
    '0.000|0.000|0.000,0|||0.000|0.000|0.000, |0,Y";'
)


def _tencent_hk_sample() -> str:
    fields = ["0"] * 38
    fields[0] = "100"
    fields[1] = "智谱"
    fields[2] = "02513"
    fields[3] = "556.000"
    fields[4] = "510.000"
    fields[5] = "524.000"
    fields[6] = "13351395.0"
    fields[9] = "556.000"
    fields[10] = "0"
    fields[29] = "13351395.0"
    fields[30] = "2026/12/21 15:09:36"
    fields[31] = "46.000"
    fields[32] = "9.02"
    fields[33] = "562.500"
    fields[34] = "522.500"
    fields[35] = "556.000"
    fields[36] = "13351395.0"
    fields[37] = "7300943137.900"
    return f'v_hk02513="{"~".join(fields)}";'


class TestNormalizeHK:
    def test_sina_hk_fields_and_units(self):
        row = normalize_sina(_SINA_HK_SAMPLE).row(0, named=True)
        assert row["symbol"] == "02513.HK"
        assert row["name"] == "智谱"
        assert row["last_price"] == pytest.approx(555.5)
        assert row["prev_close"] == pytest.approx(510.0)
        assert row["volume"] == pytest.approx(134822.58)  # 股→手
        assert row["change_pct"] == pytest.approx(0.08922)

    def test_tencent_hk_fields_and_units(self):
        row = normalize_tencent(_tencent_hk_sample()).row(0, named=True)
        assert row["symbol"] == "02513.HK"
        assert row["name"] == "智谱"
        assert row["last_price"] == pytest.approx(556.0)
        assert row["high"] == pytest.approx(562.5)
        assert row["volume"] == pytest.approx(133513.95)  # 股→手
        assert row["change_pct"] == pytest.approx(0.0902)

    def test_eastmoney_hk_stock_get_fields(self):
        raw = {
            "rc": 0,
            "data": {
                "f43": 555.5, "f44": 562.5, "f45": 522.5, "f46": 524.0,
                "f47": 13477258, "f48": 7370847488.0, "f57": "02513",
                "f58": "智谱", "f60": 510.0, "f86": 1797837810,
                "f169": 45.5, "f170": 8.92,
            },
        }
        row = normalize_eastmoney_hk(raw, "02513.HK").row(0, named=True)
        assert row["symbol"] == "02513.HK"
        assert row["last_price"] == pytest.approx(555.5)
        assert row["volume"] == pytest.approx(134772.58)
        assert row["change_pct"] == pytest.approx(0.0892)


def _sina_us_sample(
    regular_last: str = "134.9300",
    regular_pct: str = "-4.60",
    ext_last: str = "135.0987",
    ext_time: str = "Dec 23 03:38AM EST",
    regular_time: str = "Dec 22 04:00PM EST",
) -> str:
    f = [""] * 36
    f[0], f[1], f[2], f[3] = "英伟达", regular_last, regular_pct, "2026-12-23 16:38:35"
    f[4], f[5], f[6], f[7] = "-6.5100", "134.8950", "136.4500", "133.8900"
    f[8], f[9] = "243.1200", "118.2500"
    f[10], f[11], f[12] = "206977515", "289244270", "3238320000000"
    f[13], f[14] = "9.34", "14.450000"
    f[19] = "24000000000"
    f[20] = "69"
    f[21], f[22], f[23] = ext_last, "0.13", "0.17"
    f[24], f[25], f[26] = ext_time, regular_time, "141.4400"
    f[30] = "27996492768.5117"
    return f'var hq_str_gb_nvda="{",".join(f)}";'


class TestNormalizeUS:
    def test_extended_session_price_chosen(self):
        """夜盘/盘后更新时间晚于常规收盘 → 取扩展时段价，基准为最近常规收盘。"""
        row = normalize_sina(_sina_us_sample()).row(0, named=True)
        assert row["symbol"] == "NVDA.US"
        assert row["name"] == "英伟达"
        assert row["last_price"] == pytest.approx(135.0987)
        assert row["prev_close"] == pytest.approx(134.93)
        assert row["change_pct"] == pytest.approx((135.0987 - 134.93) / 134.93, rel=1e-6)
        assert row["volume"] == pytest.approx(2069775.15)  # 股→手
        assert row["amount"] == pytest.approx(27996492768.5117)
        assert row["source"] == "sina"
        expected_ts = int(datetime(2026, 12, 23, 3, 38, tzinfo=US_TZ).timestamp() * 1000)
        assert row["ts_ms"] == expected_ts
        # 美东 04:00 为日界：03:38 仍归属 12-22 美股交易日
        assert str(row["trade_date"]) == "2026-12-22"

    def test_regular_session_price_chosen(self):
        """常规更新时间晚于扩展时段 → 取 f[1]，涨跌幅百分数转小数制。"""
        text = _sina_us_sample(
            ext_time="Dec 21 08:00PM EST", regular_time="Dec 22 04:00PM EST"
        )
        row = normalize_sina(text).row(0, named=True)
        assert row["last_price"] == pytest.approx(134.93)
        assert row["prev_close"] == pytest.approx(141.44)
        assert row["change_pct"] == pytest.approx(-0.046)
        assert str(row["trade_date"]) == "2026-12-22"

    def test_zero_extended_price_falls_back_regular(self):
        text = _sina_us_sample(ext_last="0.00")
        row = normalize_sina(text).row(0, named=True)
        assert row["last_price"] == pytest.approx(134.93)

    def test_zero_regular_price_and_no_ext_ignored(self):
        text = _sina_us_sample(regular_last="0.0000", ext_last="0.00")
        assert normalize_sina(text).is_empty()

    def test_columns_match_schema(self):
        df = normalize_sina(_sina_us_sample())
        assert df.columns == FREE_REALTIME_COLUMNS
