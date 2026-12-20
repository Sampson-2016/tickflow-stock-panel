"""人气榜聚合模型的口径测试。

覆盖: 热度分归一化、共识度、涨跌幅中位数与区间、涨跌停标记、统计卡片、
空榜单与缺字段降级。全部为纯函数, 不触网。
"""
from __future__ import annotations

import json

from app.custom.hotlist.model import (
    HotList,
    HotListItem,
    PlateItem,
    build_snapshot,
)


def item(rank: int, symbol: str, name: str = "", pct: float | None = None, **kw) -> HotListItem:
    return HotListItem(rank=rank, symbol=symbol, name=name, change_pct=pct, **kw)


def make_list(key: str, weight: float, items: list[HotListItem]) -> HotList:
    return HotList(key=key, name=key, source="测试源", weight=weight, items=tuple(items))


def stock_by_symbol(snapshot: dict, symbol: str) -> dict:
    return next(s for s in snapshot["stocks"] if s["symbol"] == symbol)


# ── 热度分 ────────────────────────────────────────────────────────────


def test_score_is_normalized_to_pool_maximum() -> None:
    """热度分 = Σ(权重 x 名次位置系数), 归一化到池内最高 = 100。"""
    lists = [
        make_list("a", 0.4, [item(1, "X"), item(2, "Y"), item(3, "Z")]),
        make_list("b", 0.1, [item(1, "X"), item(2, "W")]),
    ]

    snapshot = build_snapshot(lists, [], generated_at="2026-12-19 10:00:00")

    # raw: X=0.4+0.1=0.5, Y=0.4x(1-1/3), Z=0.4x(1-2/3), W=0.1x(1-1/2)
    assert stock_by_symbol(snapshot, "X")["score"] == 100.0
    assert stock_by_symbol(snapshot, "Y")["score"] == 53.3
    assert stock_by_symbol(snapshot, "Z")["score"] == 26.7
    assert stock_by_symbol(snapshot, "W")["score"] == 10.0


def test_stocks_are_sorted_by_raw_score_descending() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X"), item(2, "Y"), item(3, "Z")]),
        make_list("b", 0.1, [item(1, "X"), item(2, "W")]),
    ]

    snapshot = build_snapshot(lists, [], generated_at="t")

    assert [s["symbol"] for s in snapshot["stocks"]] == ["X", "Y", "Z", "W"]


def test_rank_position_uses_list_length_not_fixed_denominator() -> None:
    """名次位置系数按该榜实际长度计算: 10 名榜的第 5 名不等于 100 名榜的第 5 名。"""
    short = [make_list("a", 1.0, [item(r, f"S{r}") for r in range(1, 11)])]
    long = [make_list("a", 1.0, [item(r, f"S{r}") for r in range(1, 101)])]

    short_score = stock_by_symbol(build_snapshot(short, [], generated_at="t"), "S5")["score"]
    long_score = stock_by_symbol(build_snapshot(long, [], generated_at="t"), "S5")["score"]

    assert short_score == 60.0  # (1 - 4/10) ÷ 榜内最高 1.0
    assert long_score == 96.0  # (1 - 4/100) ÷ 榜内最高 1.0
    assert long_score > short_score


# ── 共识度 ────────────────────────────────────────────────────────────


def test_consensus_is_100_when_all_lists_agree() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X"), item(2, "Y"), item(3, "Z")]),
        make_list("b", 0.4, [item(1, "X"), item(2, "Y"), item(3, "Z")]),
    ]

    snapshot = build_snapshot(lists, [], generated_at="t")

    assert stock_by_symbol(snapshot, "X")["consensus"] == 100
    assert stock_by_symbol(snapshot, "X")["sd"] == 0.0


def test_consensus_drops_when_ranks_diverge() -> None:
    """共识度 = 100 / (1 + 名次标准差/7)。名次 [1, 5] → sd=2 → 78。"""
    lists = [
        make_list("a", 0.4, [item(r, f"A{r}") for r in range(1, 6)]),
        make_list("b", 0.4, [item(r, f"B{r}") for r in range(1, 6)]),
    ]
    # 让同一只票在两个榜分别排第 1 和第 5
    lists[1] = make_list("b", 0.4, [item(1, "A5"), item(2, "B2"), item(3, "B3"), item(4, "B4"), item(5, "A1")])

    snapshot = build_snapshot(lists, [], generated_at="t")
    diverged = stock_by_symbol(snapshot, "A1")

    assert diverged["ranks"] == {"a": 1, "b": 5}
    assert diverged["sd"] == 2.0
    assert diverged["consensus"] == 78


# ── 涨跌幅口径 ────────────────────────────────────────────────────────


def test_change_pct_is_median_across_sources_with_range() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X", pct=0.01)]),
        make_list("b", 0.4, [item(1, "X", pct=0.03)]),
        make_list("c", 0.1, [item(1, "X", pct=0.02)]),
    ]

    x = stock_by_symbol(build_snapshot(lists, [], generated_at="t"), "X")

    assert x["change_pct"] == 0.02
    assert x["change_pct_min"] == 0.01
    assert x["change_pct_max"] == 0.03


def test_change_pct_median_of_even_count_averages_middle_two() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X", pct=0.01)]),
        make_list("b", 0.4, [item(1, "X", pct=0.04)]),
    ]

    x = stock_by_symbol(build_snapshot(lists, [], generated_at="t"), "X")

    assert x["change_pct"] == 0.025


def test_missing_change_pct_stays_null_and_is_not_treated_as_zero() -> None:
    """缺涨跌幅不能伪装成 0 —— 否则会被算进平盘, 也会拉低均值。"""
    lists = [make_list("a", 0.4, [item(1, "X"), item(2, "Y", pct=0.02)])]

    snapshot = build_snapshot(lists, [], generated_at="t")
    x = stock_by_symbol(snapshot, "X")

    assert x["change_pct"] is None
    assert x["change_pct_min"] is None
    assert snapshot["stats"]["flat"] == 1
    assert snapshot["stats"]["up"] == 1
    assert snapshot["stats"]["avg_change_pct"] == 0.02


def test_limit_flags_use_any_source_not_median() -> None:
    """任一源 ≥9.8% 即标记涨停, 避免中位数把涨跌停抹平。"""
    lists = [
        make_list("a", 0.4, [item(1, "X", pct=0.0998)]),
        make_list("b", 0.4, [item(1, "X", pct=0.01)]),
        make_list("c", 0.1, [item(1, "X", pct=-0.0999)]),
    ]

    snapshot = build_snapshot(lists, [], generated_at="t")
    x = stock_by_symbol(snapshot, "X")

    assert x["change_pct"] == 0.01  # 中位数仍为 1%
    assert x["limit_up"] is True
    assert x["limit_down"] is True
    assert snapshot["stats"]["limit_up"] == 1
    assert snapshot["stats"]["limit_down"] == 1


def test_limit_flags_ignore_values_below_threshold() -> None:
    lists = [make_list("a", 0.4, [item(1, "X", pct=0.0979), item(2, "Y", pct=-0.0979)])]

    snapshot = build_snapshot(lists, [], generated_at="t")

    assert stock_by_symbol(snapshot, "X")["limit_up"] is False
    assert stock_by_symbol(snapshot, "Y")["limit_down"] is False


# ── 覆盖与统计 ────────────────────────────────────────────────────────


def test_appear_best_avg_and_resonance_counts() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X"), item(2, "Y"), item(3, "Z")]),
        make_list("b", 0.4, [item(1, "X"), item(2, "Y")]),
        make_list("c", 0.1, [item(1, "X")]),
    ]

    snapshot = build_snapshot(lists, [], generated_at="t")
    x = stock_by_symbol(snapshot, "X")
    y = stock_by_symbol(snapshot, "Y")
    z = stock_by_symbol(snapshot, "Z")

    assert (x["appear"], x["best"], x["avg"]) == (3, 1, 1.0)
    assert (y["appear"], y["best"], y["avg"]) == (2, 2, 2.0)
    assert z["appear"] == 1
    assert snapshot["stats"]["list_count"] == 3
    assert snapshot["stats"]["total"] == 3
    assert snapshot["stats"]["full_coverage"] == 1
    assert snapshot["stats"]["resonance"] == 2  # ≥ max(2, N-1) = 2


def test_single_list_cannot_resonate() -> None:
    """只有一个榜时共振门槛仍是 2 榜, 没有任何票能满足。"""
    lists = [make_list("a", 1.0, [item(1, "X"), item(2, "Y")])]

    stats = build_snapshot(lists, [], generated_at="t")["stats"]

    assert stats["full_coverage"] == 2
    assert stats["resonance"] == 0


def test_up_down_flat_split_uses_median_change_pct() -> None:
    lists = [
        make_list(
            "a",
            1.0,
            [
                item(1, "UP", pct=0.05),
                item(2, "DOWN", pct=-0.02),
                item(3, "FLAT", pct=0.0),
                item(4, "TINY", pct=0.000001),
            ],
        )
    ]

    stats = build_snapshot(lists, [], generated_at="t")["stats"]

    assert (stats["up"], stats["down"], stats["flat"]) == (1, 1, 2)
    assert stats["avg_change_pct"] == 0.0075


def test_concepts_are_unioned_and_meta_kept_per_list() -> None:
    lists = [
        make_list(
            "a",
            0.4,
            [item(1, "X", "常山北明", pct=0.01, heat=100.0, rank_chg=3, concepts=("华为昇腾",), popularity="持续上榜")],
        ),
        make_list("b", 0.4, [item(2, "X", "常山北明", pct=0.02, heat=50.0, concepts=("华为盘古",))]),
    ]

    x = stock_by_symbol(build_snapshot(lists, [], generated_at="t"), "X")

    assert set(x["concepts"]) == {"华为昇腾", "华为盘古"}
    assert x["ranks"] == {"a": 1, "b": 2}
    assert x["change_pcts"] == {"a": 0.01, "b": 0.02}
    assert x["meta"]["a"] == {"heat": 100.0, "rank_chg": 3, "popularity": "持续上榜"}
    assert x["meta"]["b"]["heat"] == 50.0
    assert x["meta"]["b"]["popularity"] == ""


def test_later_list_fills_missing_name() -> None:
    lists = [
        make_list("a", 0.4, [item(1, "X", "")]),
        make_list("b", 0.4, [item(1, "X", "二六三")]),
    ]

    assert stock_by_symbol(build_snapshot(lists, [], generated_at="t"), "X")["name"] == "二六三"


# ── 板块与边界 ────────────────────────────────────────────────────────


def test_plates_are_passed_through_with_ratio_change_pct() -> None:
    plates = [
        PlateItem(rank=1, code="885894", name="海南自贸区", change_pct=0.0477, hot_tag="首次上榜", tag="9家涨停", heat=18873.0),
        PlateItem(rank=2, code="886069", name="人形机器人", change_pct=-0.0205),
    ]

    snapshot = build_snapshot([], plates, generated_at="t")

    assert snapshot["plates"][0] == {
        "rank": 1,
        "code": "885894",
        "name": "海南自贸区",
        "change_pct": 0.0477,
        "hot_tag": "首次上榜",
        "tag": "9家涨停",
        "heat": 18873.0,
    }
    assert snapshot["plates"][1]["hot_tag"] == ""


def test_empty_input_produces_empty_snapshot_without_zero_division() -> None:
    snapshot = build_snapshot([], [], generated_at="2026-12-19 10:00:00")

    assert snapshot["lists"] == []
    assert snapshot["stocks"] == []
    assert snapshot["plates"] == []
    assert snapshot["stats"] == {
        "list_count": 0,
        "total": 0,
        "up": 0,
        "down": 0,
        "flat": 0,
        "limit_up": 0,
        "limit_down": 0,
        "avg_change_pct": None,
        "full_coverage": 0,
        "resonance": 0,
    }


def test_empty_list_is_dropped_from_list_count() -> None:
    lists = [make_list("a", 0.4, [item(1, "X")]), make_list("b", 0.4, [])]

    snapshot = build_snapshot(lists, [], generated_at="t")

    assert snapshot["stats"]["list_count"] == 1
    assert [entry["key"] for entry in snapshot["lists"]] == ["a"]


def test_snapshot_is_json_serializable() -> None:
    lists = [make_list("a", 0.4, [item(1, "X", "二六三", pct=0.01, concepts=("云办公",))])]
    plates = [PlateItem(rank=1, code="885894", name="海南自贸区", change_pct=0.0477)]

    payload = build_snapshot(lists, plates, generated_at="2026-12-19 10:00:00")

    assert json.loads(json.dumps(payload, ensure_ascii=False))["stocks"][0]["symbol"] == "X"
