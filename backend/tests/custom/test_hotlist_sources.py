"""热榜数据源解析测试。

夹具全部取自 2026-12-19 本机实测响应结构(同花顺/东财), 雪球取公开文档结构。
解析函数必须是纯函数: 失败一律抛 ``HotListFetchError``, 不允许返回空榜单。
"""
from __future__ import annotations

import pytest

from app.custom.hotlist.sources import (
    LIST_SPECS,
    HotListFetchError,
    parse_em_rank,
    parse_ths_plate,
    parse_ths_stock,
    parse_xq_hot,
)

THS_STOCK_PAYLOAD = {
    "status_code": 0,
    "data": {
        "stock_list": [
            {
                "market": 17,
                "code": "600418",
                "rate": "413474.0",
                "rise_and_fall": 0.0557,
                "name": "江淮汽车",
                "hot_rank_chg": 0,
                "tag": {"concept_tag": ["飞行汽车(eVTOL)", "华为汽车"]},
                "order": 1,
            },
            {
                "market": 33,
                "code": "002467",
                "rate": "130169.0",
                "rise_and_fall": 10.0211,
                "name": "二六三",
                "hot_rank_chg": -2,
                "tag": {"concept_tag": ["云办公", "Web3.0"], "popularity_tag": "9天6板\n"},
                "order": 2,
            },
            {
                "market": 33,
                "code": "000721",
                "rate": "113029.0",
                "rise_and_fall": -8.284,
                "name": "西安饮食",
                "hot_rank_chg": 5,
                "order": 3,
            },
        ]
    },
}

THS_PLATE_PAYLOAD = {
    "status_code": 0,
    "data": {
        "plate_list": [
            {
                "code": "885894",
                "rise_and_fall": 4.7722,
                "hot_rank_chg": 0,
                "hot_tag": "首次上榜",
                "rate": "18873.0",
                "name": "海南自贸区",
                "tag": "9家涨停",
                "order": 1,
            },
            {
                "code": "886069",
                "rise_and_fall": -2.0501,
                "hot_tag": "连续46天上榜",
                "rate": "14213.5",
                "name": "人形机器人",
                "order": 2,
            },
        ]
    },
}

EM_RANK_PAYLOAD = {
    "globalId": "786e4c21-70dc-435a-93bb-38",
    "message": "OK",
    "status": 0,
    "code": 0,
    "data": [
        {"sc": "SH600418", "rk": 1, "rc": 0, "hisRc": 340},
        {"sc": "SZ000721", "rk": 2, "rc": 0, "hisRc": -1},
        {"sc": "BAD", "rk": 3, "rc": 0, "hisRc": 0},
    ],
}

XQ_HOT_PAYLOAD = {
    "data": {
        "items": [
            {"code": "SZ300308", "name": "中际旭创", "percent": -1.31, "exchange": "SZ", "ad": 0, "value": 13485},
            {"code": "SH600519", "name": "贵州茅台", "percent": 2.02, "exchange": "SH", "ad": 0},
            {"code": "SZ000001", "name": "广告位", "percent": 0.0, "exchange": "SZ", "ad": 1},
        ]
    }
}


# ── 榜单定义 ──────────────────────────────────────────────────────────


def test_list_specs_weights_sum_to_one() -> None:
    assert sum(spec.weight for spec in LIST_SPECS) == pytest.approx(1.0)


def test_list_specs_cover_the_four_source_lists() -> None:
    assert [spec.key for spec in LIST_SPECS] == ["ths_h24", "ths_h1", "em", "xq"]


# ── 同花顺股票榜 ──────────────────────────────────────────────────────


def test_parse_ths_stock_converts_percent_to_ratio() -> None:
    """同花顺 rise_and_fall 是百分数(10.0211 = +10.02%), 内部统一小数制。"""
    hot_list = parse_ths_stock(THS_STOCK_PAYLOAD, key="ths_h1", name="1小时", weight=0.1)

    assert hot_list.items[1].change_pct == pytest.approx(0.100211)
    assert hot_list.items[2].change_pct == pytest.approx(-0.08284)


def test_parse_ths_stock_maps_codes_to_project_symbol_format() -> None:
    hot_list = parse_ths_stock(THS_STOCK_PAYLOAD, key="ths_h1", name="1小时", weight=0.1)

    assert [i.symbol for i in hot_list.items] == ["600418.SH", "002467.SZ", "000721.SZ"]


def test_parse_ths_stock_keeps_rank_heat_chg_and_tags() -> None:
    hot_list = parse_ths_stock(THS_STOCK_PAYLOAD, key="ths_h1", name="1小时", weight=0.1)
    second = hot_list.items[1]

    assert second.rank == 2
    assert second.name == "二六三"
    assert second.heat == pytest.approx(130169.0)
    assert second.rank_chg == -2
    assert second.concepts == ("云办公", "Web3.0")
    assert second.popularity == "9天6板"  # 换行被剥掉


def test_parse_ths_stock_tolerates_missing_tag() -> None:
    hot_list = parse_ths_stock(THS_STOCK_PAYLOAD, key="ths_h1", name="1小时", weight=0.1)
    third = hot_list.items[2]

    assert third.concepts == ()
    assert third.popularity == ""


def test_parse_ths_stock_falls_back_to_position_when_order_missing() -> None:
    payload = {"status_code": 0, "data": {"stock_list": [{"code": "600418", "name": "江淮汽车"}]}}

    hot_list = parse_ths_stock(payload, key="ths_h1", name="1小时", weight=0.1)

    assert hot_list.items[0].rank == 1
    assert hot_list.items[0].change_pct is None


@pytest.mark.parametrize(
    "payload",
    [
        {"status_code": -1, "status_msg": "Param Error."},
        {"status_code": 0, "data": {"stock_list": []}},
        {"status_code": 0, "data": {}},
        {"data": {"stock_list": [{"code": "600418"}]}},
        [],
        None,
    ],
)
def test_parse_ths_stock_rejects_unusable_payload(payload: object) -> None:
    with pytest.raises(HotListFetchError):
        parse_ths_stock(payload, key="ths_h1", name="1小时", weight=0.1)


def test_parse_ths_stock_skips_rows_with_unusable_code() -> None:
    payload = {
        "status_code": 0,
        "data": {"stock_list": [{"code": "600418", "name": "江淮汽车"}, {"code": "", "name": "空"}, {"code": "abc", "name": "脏"}]},
    }

    hot_list = parse_ths_stock(payload, key="ths_h1", name="1小时", weight=0.1)

    assert [i.symbol for i in hot_list.items] == ["600418.SH"]


def test_parse_ths_stock_raises_when_all_rows_are_unusable() -> None:
    payload = {"status_code": 0, "data": {"stock_list": [{"code": "", "name": "空"}]}}

    with pytest.raises(HotListFetchError):
        parse_ths_stock(payload, key="ths_h1", name="1小时", weight=0.1)


# ── 同花顺概念板块榜 ──────────────────────────────────────────────────


def test_parse_ths_plate_converts_percent_and_keeps_tags() -> None:
    plates = parse_ths_plate(THS_PLATE_PAYLOAD)

    assert plates[0].rank == 1
    assert plates[0].code == "885894"
    assert plates[0].name == "海南自贸区"
    assert plates[0].change_pct == pytest.approx(0.047722)
    assert plates[0].hot_tag == "首次上榜"
    assert plates[0].tag == "9家涨停"
    assert plates[0].heat == pytest.approx(18873.0)
    assert plates[1].tag == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"status_code": -1, "status_msg": "Param Error."},
        {"status_code": 0, "data": {"plate_list": []}},
        {"status_code": 0},
        None,
    ],
)
def test_parse_ths_plate_rejects_unusable_payload(payload: object) -> None:
    with pytest.raises(HotListFetchError):
        parse_ths_plate(payload)


# ── 东方财富人气榜 ────────────────────────────────────────────────────


def test_parse_em_rank_returns_symbols_and_rank_changes() -> None:
    rows = parse_em_rank(EM_RANK_PAYLOAD)

    assert [(r.symbol, r.rank, r.rank_chg) for r in rows] == [
        ("600418.SH", 1, 340),
        ("000721.SZ", 2, -1),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"status": 1, "message": "bad", "data": []},
        {"status": 0, "data": []},
        {"status": 0, "data": [{"sc": "BAD", "rk": 1}]},
        None,
    ],
)
def test_parse_em_rank_rejects_unusable_payload(payload: object) -> None:
    with pytest.raises(HotListFetchError):
        parse_em_rank(payload)


# ── 雪球热股榜 ────────────────────────────────────────────────────────


def test_parse_xq_hot_filters_ads_and_converts_percent() -> None:
    hot_list = parse_xq_hot(XQ_HOT_PAYLOAD, key="xq", name="雪球热股榜", weight=0.1)

    assert [i.symbol for i in hot_list.items] == ["300308.SZ", "600519.SH"]
    assert hot_list.items[0].change_pct == pytest.approx(-0.0131)
    assert hot_list.items[0].heat == pytest.approx(13485.0)
    assert hot_list.items[1].heat is None
    assert hot_list.items[1].rank == 2  # 广告位不占名次


@pytest.mark.parametrize(
    "payload",
    [
        {"error_description": "遇到错误", "error_code": "400016"},
        {"data": {"items": []}},
        {"data": {}},
        None,
    ],
)
def test_parse_xq_hot_rejects_unusable_payload(payload: object) -> None:
    with pytest.raises(HotListFetchError):
        parse_xq_hot(payload, key="xq", name="雪球热股榜", weight=0.1)
