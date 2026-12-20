"""免费实时行情的数据契约.

所有免费数据源(新浪/腾讯/东财/同花顺)统一归一到这里的 ``FreeQuote`` /
``IntradayBar``; 服务层/评估器/落盘/前端只认这两个结构, 不感知上游字段差异.

单位约定(全模块统一, 跨源比对时不再换算):

============  ==========  ==========================================
字段          单位        说明
============  ==========  ==========================================
volume        手          1 手 = 100 股
amount        元          成交额
change_pct    小数制      0.0125 表示 1.25%
amplitude     小数制      (最高-最低)/昨收
turnover_rate 小数制      换手率
============  ==========  ==========================================
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable

#: 免费数据源 key. 顺序即 UI 展示顺序.
SOURCE_KEYS: tuple[str, ...] = ("sina", "tencent", "eastmoney", "ths")

#: 免费数据源中文名.
SOURCE_LABELS: dict[str, str] = {
    "sina": "新浪财经",
    "tencent": "腾讯财经",
    "eastmoney": "东方财富",
    "ths": "同花顺",
    "mock": "模拟行情",
}

#: 可轮询的交易时段段.
SESSION_WINDOWS: tuple[str, ...] = ("morning", "afternoon")

#: 每个数据源的轮询间隔范围(秒).
INTERVAL_MIN = 6.0
INTERVAL_MAX = 60.0
INTERVAL_DEFAULT = 15.0


class SourceFetchError(RuntimeError):
    """上游行情源请求或解析失败.

    约定: 适配器遇到空响应/字段缺失/编码错误必须抛本异常, **不允许静默返回空
    列表**. 否则熔断器无法感知失败, 会把"源挂了"误判成"今天没行情", 熔断形同
    虚设, 也违反 CONTRIBUTING.md 对 fail-closed 的要求.
    """


@dataclass(frozen=True)
class FreeQuote:
    """标准化实时快照."""

    symbol: str
    name: str | None
    last_price: float
    prev_close: float
    open: float
    high: float
    low: float
    volume: int
    amount: float
    change_pct: float
    change_amount: float
    amplitude: float
    turnover_rate: float
    quote_ts: int
    source: str
    bid_prices: tuple[float, ...] = ()
    bid_volumes: tuple[int, ...] = ()
    ask_prices: tuple[float, ...] = ()
    ask_volumes: tuple[int, ...] = ()
    data_date: str | None = None
    """行情所属交易日. 周末或非交易时段取到的是上一交易日数据, UI 必须透传显示."""


@dataclass(frozen=True)
class IntradayBar:
    """1 分钟分时."""

    symbol: str
    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int
    amount: float
    avg_price: float | None
    source: str


@dataclass(frozen=True)
class DailyBar:
    """日 K. ``adjust`` 标记复权口径(``qfq`` 前复权 / ``none`` 不复权)."""

    symbol: str
    date: date
    open: float
    high: float
    low: float
    close: float
    volume: int
    amount: float
    adjust: str
    source: str


@runtime_checkable
class FreeQuoteSource(Protocol):
    """免费行情源适配器契约.

    实现方必须保证: 失败时抛 :class:`SourceFetchError`, 不返回空列表.
    """

    key: str
    label: str
    supports_batch: bool
    """是否支持一次请求多只标的. 不支持的源(如同花顺)由调度层串行化处理."""

    async def fetch_quotes(
        self, symbols: list[str], timeout: float
    ) -> list[FreeQuote]:
        """拉取实时快照."""

    async def fetch_intraday(
        self, symbols: list[str], timeout: float
    ) -> list[IntradayBar]:
        """拉取 1 分钟分时. 不支持时抛 :class:`SourceFetchError`."""
