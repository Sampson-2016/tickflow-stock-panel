"""测试台用的确定性数据源。

只在 ``mode=mock`` 时使用: 不触网、不受交易时段限制, 也不写任何真实源站缓存。
数据是固定夹具, 用来验证聚合口径与前端交互, 不能当作行情使用。
"""
from __future__ import annotations

from app.custom.hotlist.model import HotList, HotListItem, PlateItem
from app.custom.hotlist.sources import HotListFetchError, ListSpec

#: symbol → (名称, 涨跌幅[小数制], 热度, 概念, 人气标签)
_STOCKS: dict[str, tuple[str, float, float, tuple[str, ...], str]] = {
    "000158.SZ": ("常山北明", 0.0109, 7674046.0, ("华为昇腾", "华为盘古"), "持续上榜"),
    "002467.SZ": ("二六三", 0.0376, 5908475.0, ("云办公", "Web3.0"), "9天6板"),
    "000721.SZ": ("西安饮食", 0.1002, 5520830.0, ("预制菜", "职业教育"), "10天7板"),
    "300308.SZ": ("中际旭创", -0.0131, 4314829.0, ("共封装光学(CPO)", "光模块"), "人气龙头"),
    "002242.SZ": ("九阳股份", 0.0186, 3104222.0, ("小家电",), ""),
    "603009.SH": ("北特科技", -0.1001, 2895119.0, ("人形机器人", "丝杠"), "跌停"),
    "002268.SZ": ("电科网安", 0.0596, 2411003.0, ("数字货币", "跨境支付(CIPS)"), "12天6板"),
    "600418.SH": ("江淮汽车", 0.0006, 1980000.0, ("飞行汽车(eVTOL)", "华为汽车"), ""),
    "600519.SH": ("贵州茅台", 0.0202, 11715.0, ("白酒概念",), ""),
}

#: 榜单 key → 榜单内顺序(symbol)
_ORDERS: dict[str, tuple[str, ...]] = {
    "ths_h24": (
        "000158.SZ",
        "002467.SZ",
        "000721.SZ",
        "300308.SZ",
        "002242.SZ",
        "603009.SH",
        "002268.SZ",
        "600418.SH",
    ),
    "ths_h1": (
        "002467.SZ",
        "000721.SZ",
        "000158.SZ",
        "002268.SZ",
        "300308.SZ",
        "600418.SH",
        "002242.SZ",
        "603009.SH",
    ),
    "em": (
        "002467.SZ",
        "000158.SZ",
        "002242.SZ",
        "000721.SZ",
        "002268.SZ",
        "603009.SH",
        "300308.SZ",
        "600418.SH",
    ),
    "xq": ("300308.SZ", "600519.SH", "002242.SZ", "603009.SH", "000158.SZ", "000721.SZ"),
}

_PLATES: tuple[PlateItem, ...] = (
    PlateItem(1, "885894", "海南自贸区", 0.0477, "首次上榜", "9家涨停", 18873.0),
    PlateItem(2, "886069", "人形机器人", -0.0205, "连续46天上榜", "4家涨停", 14213.5),
    PlateItem(3, "886033", "共封装光学(CPO)", -0.022, "连续354天上榜", "", 13153.5),
    PlateItem(4, "885517", "机器人概念", -0.0141, "连续45天上榜", "12家涨停", 10661.7),
    PlateItem(5, "886042", "存储芯片", -0.0103, "连续307天上榜", "4家涨停", 4322.2),
    PlateItem(6, "885959", "PCB概念", -0.0182, "连续177天上榜", "1家涨停", 3443.7),
)


class MockGateway:
    """固定夹具网关。"""

    async def fetch_list(self, spec: ListSpec) -> HotList:
        order = _ORDERS.get(spec.key)
        if order is None:
            raise HotListFetchError(f"mock 数据没有榜单 {spec.key}")
        items = []
        for rank, symbol in enumerate(order, start=1):
            name, change_pct, heat, concepts, popularity = _STOCKS[symbol]
            items.append(
                HotListItem(
                    rank=rank,
                    symbol=symbol,
                    name=name,
                    change_pct=change_pct,
                    heat=heat,
                    rank_chg=0,
                    concepts=concepts,
                    popularity=popularity,
                )
            )
        return HotList(
            key=spec.key, name=spec.name, source=spec.source, weight=spec.weight, items=tuple(items)
        )

    async def fetch_plates(self) -> list[PlateItem]:
        return list(_PLATES)

    def drain_warnings(self) -> list[dict]:
        return []
