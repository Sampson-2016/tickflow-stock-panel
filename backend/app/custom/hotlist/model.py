"""人气榜聚合模型 —— 纯函数, 不触网。

口径(与前端展示一一对应):

* **热度分** = Σ(榜单权重 x 名次位置系数), 位置系数 = ``1 - (名次-1)/榜长``,
  再按池内最高值归一化到 0-100。
* **共识度** = ``100 / (1 + 名次标准差 / 7)`` —— 各站位次越一致越接近 100。
* **涨跌幅**取各源中位数, 同时保留多源区间; 缺值保持 ``None``, 不伪装成 0。
* **涨停/跌停**按"任一源 ≥9.8% / ≤-9.8%"判定, 避免中位数把涨跌停抹平。

单位: 所有 ``change_pct`` 均为**小数制**(0.0376 = 3.76%), 与项目实时行情契约一致。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from statistics import median

#: 涨停/跌停判定阈值(小数制)。沿用"任一源达到即标记"的宽松口径,
#: 不区分主板 10% / 科创创业板 20% / ST 5% —— 它只是热度标记, 不是交易规则。
LIMIT_UP_RATIO = 0.098
LIMIT_DOWN_RATIO = -0.098

#: 共识度分母里的标准差刻度: 名次差 7 位约等于共识度掉到 50。
CONSENSUS_SCALE = 7.0

#: 涨跌幅绝对值小于该值视为平盘(0.001%), 避免浮点噪声把 0 判成上涨。
FLAT_EPSILON = 1e-5


@dataclass(frozen=True)
class HotListItem:
    """单个榜单里的一行。"""

    rank: int
    symbol: str
    name: str = ""
    change_pct: float | None = None
    heat: float | None = None
    rank_chg: int | None = None
    concepts: tuple[str, ...] = ()
    popularity: str = ""
    price: float | None = None


@dataclass(frozen=True)
class HotList:
    """一个来源榜单。"""

    key: str
    name: str
    source: str
    weight: float
    items: tuple[HotListItem, ...]


@dataclass(frozen=True)
class PlateItem:
    """同花顺概念板块热度榜的一行。"""

    rank: int
    code: str
    name: str
    change_pct: float | None = None
    hot_tag: str = ""
    tag: str = ""
    heat: float | None = None


@dataclass
class _Accumulator:
    symbol: str
    name: str = ""
    ranks: dict[str, int] = field(default_factory=dict)
    change_pcts: dict[str, float | None] = field(default_factory=dict)
    meta: dict[str, dict] = field(default_factory=dict)
    concepts: set[str] = field(default_factory=set)
    price: float | None = None


def _round_pct(value: float | None) -> float | None:
    """涨跌幅保留 0.01% 精度(小数制 4 位)。"""
    return None if value is None else round(value, 4)


def _position_score(rank: int, length: int) -> float:
    return 1.0 - (rank - 1) / max(1, length)


def build_snapshot(
    lists: Sequence[HotList],
    plates: Sequence[PlateItem],
    *,
    generated_at: str,
) -> dict:
    """把多个榜单合并成前端可直接渲染的快照。

    空榜单会被丢弃(不计入榜单数, 也不参与归一化), 避免"源挂了"被当成"榜变短了"。
    """
    usable = [hot_list for hot_list in lists if hot_list.items]
    by_key = {hot_list.key: hot_list for hot_list in usable}

    stocks: dict[str, _Accumulator] = {}
    for hot_list in usable:
        for item in hot_list.items:
            acc = stocks.get(item.symbol)
            if acc is None:
                acc = _Accumulator(symbol=item.symbol, name=item.name)
                stocks[item.symbol] = acc
            elif not acc.name and item.name:
                acc.name = item.name
            acc.ranks[hot_list.key] = item.rank
            acc.change_pcts[hot_list.key] = item.change_pct
            acc.meta[hot_list.key] = {
                "heat": item.heat,
                "rank_chg": item.rank_chg,
                "popularity": item.popularity,
            }
            acc.concepts.update(item.concepts)
            if acc.price is None:
                acc.price = item.price

    rows: list[dict] = []
    for acc in stocks.values():
        keys = list(acc.ranks)
        ranks = [acc.ranks[key] for key in keys]
        best = min(ranks)
        avg = sum(ranks) / len(ranks)
        sd = (sum((r - avg) ** 2 for r in ranks) / len(ranks)) ** 0.5

        raw = 0.0
        for key in keys:
            hot_list = by_key[key]
            raw += hot_list.weight * _position_score(acc.ranks[key], len(hot_list.items))

        available = sorted(v for v in acc.change_pcts.values() if v is not None)
        pct_median = median(available) if available else None
        pct_min = available[0] if available else None
        pct_max = available[-1] if available else None

        rows.append(
            {
                "symbol": acc.symbol,
                "name": acc.name,
                "ranks": dict(acc.ranks),
                "change_pcts": {k: _round_pct(v) for k, v in acc.change_pcts.items()},
                "meta": acc.meta,
                "concepts": sorted(acc.concepts),
                "appear": len(keys),
                "best": best,
                "avg": round(avg, 2),
                "sd": round(sd, 2),
                "consensus": round(100 / (1 + sd / CONSENSUS_SCALE)),
                "raw": raw,
                "score": 0.0,
                "change_pct": _round_pct(pct_median),
                "change_pct_min": _round_pct(pct_min),
                "change_pct_max": _round_pct(pct_max),
                # 涨跌停按未取整的原始值判定, 避免 9.796% 被四舍五入成 9.8% 后误标。
                "limit_up": pct_max is not None and pct_max >= LIMIT_UP_RATIO,
                "limit_down": pct_min is not None and pct_min <= LIMIT_DOWN_RATIO,
                "price": acc.price,
            }
        )

    max_raw = max((row["raw"] for row in rows), default=0.0) or 1.0
    for row in rows:
        row["score"] = round(row["raw"] / max_raw * 100, 1)
    rows.sort(key=lambda row: (-row["raw"], row["symbol"]))

    list_count = len(usable)
    up = sum(1 for row in rows if (row["change_pct"] or 0) > FLAT_EPSILON)
    down = sum(1 for row in rows if (row["change_pct"] or 0) < -FLAT_EPSILON)
    with_pct = [row["change_pct"] for row in rows if row["change_pct"] is not None]

    return {
        "generated_at": generated_at,
        "lists": [
            {
                "key": hot_list.key,
                "name": hot_list.name,
                "source": hot_list.source,
                "weight": hot_list.weight,
                "items": [
                    {
                        "rank": item.rank,
                        "symbol": item.symbol,
                        "name": item.name,
                        "change_pct": _round_pct(item.change_pct),
                        "heat": item.heat,
                        "rank_chg": item.rank_chg,
                        "concepts": list(item.concepts),
                        "popularity": item.popularity,
                        "price": item.price,
                    }
                    for item in hot_list.items
                ],
            }
            for hot_list in usable
        ],
        "stocks": rows,
        "plates": [
            {
                "rank": plate.rank,
                "code": plate.code,
                "name": plate.name,
                "change_pct": _round_pct(plate.change_pct),
                "hot_tag": plate.hot_tag,
                "tag": plate.tag,
                "heat": plate.heat,
            }
            for plate in plates
        ],
        "stats": {
            "list_count": list_count,
            "total": len(rows),
            "up": up,
            "down": down,
            "flat": len(rows) - up - down,
            "limit_up": sum(1 for row in rows if row["limit_up"]),
            "limit_down": sum(1 for row in rows if row["limit_down"]),
            "avg_change_pct": round(sum(with_pct) / len(with_pct), 6) if with_pct else None,
            "full_coverage": sum(1 for row in rows if row["appear"] >= list_count),
            "resonance": sum(
                1 for row in rows if row["appear"] >= max(2, list_count - 1)
            ),
        },
    }
