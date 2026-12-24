"""市场注册表 — cn / hk / us 市场元数据的单一事实来源。

方案 A 多市场改造的地基：所有「市场特化」判断（symbol 归属、交易时段、
涨跌停、T+N、费率、交易单位）都从这里取，避免各模块各自硬编码。

设计原则（对齐 CONTRIBUTING.md 的数据契约规范）:
  - 交易时段统一按北京时间显式判断，服务器时区不参与业务逻辑。
  - 涨跌停/连板是 A 股专属概念，港美股恒为「无涨跌停」。
  - symbol 格式: A 股 600000.SH / 000001.SZ / 920344.BJ，港股 00700.HK，美股 AAPL.US。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CN_TZ = timezone(timedelta(hours=8))
try:
    US_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # Windows 等缺 tzdata 环境兜底（无 DST）
    US_TZ = timezone(timedelta(hours=-5))

MARKET_CN = "cn"
MARKET_HK = "hk"
MARKET_US = "us"

# symbol 后缀 → 市场
_SUFFIX_MAP = {
    ".SH": MARKET_CN,
    ".SZ": MARKET_CN,
    ".BJ": MARKET_CN,
    ".HK": MARKET_HK,
    ".US": MARKET_US,
}

# 市场列表（管道/API 枚举用）
ALL_MARKETS = [MARKET_CN, MARKET_HK, MARKET_US]


@dataclass(frozen=True)
class MarketMeta:
    market: str
    label: str                     # 中文名
    exchanges: tuple[str, ...]     # TickFlow exchange 代码
    t_plus: int                    # 0 = T+0, 1 = T+1
    stamp_tax: float               # 印花税率（cn 卖出单边 0.05%；hk 双边 0.1%；us 无）
    stamp_tax_double_sided: bool   # 印花税是否买卖双边都收（hk 是）
    lot_size: int                  # 最小交易单位（股/手）
    price_round: float             # 价格精度
    has_limit: bool                # 是否有涨跌停
    default_limit_pct: float | None  # 默认涨跌幅 %（cn 占位 10，实际按板块；港美股 None）
    # 交易时段（北京时间，24h 制）。跨午夜时段用 end < start 表示（美股）。
    sessions: tuple[tuple[dt_time, dt_time], ...]


_META: dict[str, MarketMeta] = {
    MARKET_CN: MarketMeta(
        market=MARKET_CN, label="A股", exchanges=("SH", "SZ", "BJ"),
        t_plus=1, stamp_tax=0.0005, stamp_tax_double_sided=False,
        lot_size=100, price_round=0.01, has_limit=True, default_limit_pct=10.0,
        sessions=((dt_time(9, 30), dt_time(11, 30)), (dt_time(13, 0), dt_time(15, 0))),
    ),
    MARKET_HK: MarketMeta(
        market=MARKET_HK, label="港股", exchanges=("HK",),
        t_plus=0, stamp_tax=0.001, stamp_tax_double_sided=True,
        lot_size=100, price_round=0.01, has_limit=False, default_limit_pct=None,
        sessions=((dt_time(9, 30), dt_time(12, 0)), (dt_time(13, 0), dt_time(16, 0))),
    ),
    MARKET_US: MarketMeta(
        market=MARKET_US, label="美股", exchanges=("US",),
        t_plus=0, stamp_tax=0.0, stamp_tax_double_sided=False,
        lot_size=1, price_round=0.01, has_limit=False, default_limit_pct=None,
        # 美东 9:30-16:00 → 北京 21:30-04:00（夏令时）/ 22:30-05:00（冬令时），取两者并集
        sessions=((dt_time(21, 30), dt_time(4, 0)), (dt_time(22, 30), dt_time(5, 0))),
    ),
}


def get_market(market: str) -> MarketMeta:
    meta = _META.get(market)
    if meta is None:
        raise ValueError(f"未知市场: {market}（可选: {ALL_MARKETS}）")
    return meta


def market_of(symbol: str) -> str:
    """从 symbol 后缀解析市场。600000.SH → cn，00700.HK → hk，AAPL.US → us。

    入参先 strip：带首尾空白的 symbol 会导致 endswith 后缀匹配失败并错误
    兜底（" 600000.SH " 曾被判为 us），且与 normalize_symbol 的行为不一致。
    """
    s = symbol.strip().upper()
    for suffix, market in _SUFFIX_MAP.items():
        if s.endswith(suffix):
            return market
    # 无后缀兜底: 6/9 开头→沪(A股)，其他数字→深(A股)，字母→美股
    code = s.split(".")[0]
    if code and code[0].isdigit():
        return MARKET_CN
    return MARKET_US


def normalize_symbol(symbol: str) -> str:
    """把外部常见写法归一化为项目符号。如 hk00700→00700.HK、AAPL→AAPL.US。"""
    s = symbol.strip().upper()
    if s.startswith("HK"):
        return s[2:].zfill(5) + ".HK"
    if s.startswith("US"):
        return s[2:] + ".US"
    if s.startswith(("SH", "SZ", "BJ")) and len(s) > 2:
        code = s[2:]
        if code.isdigit():
            return code + "." + s[:2]
    if s.endswith((".SH", ".SZ", ".BJ", ".HK", ".US")):
        return s
    if s.isdigit():
        # 纯数字 A 股代码 → 交易所后缀。
        # 北交所必须先判: 920xxx 与沪市 B 股 900xxx 同以 "9" 开头, 若先走
        # 6/9 规则会把 920344 错配成 920344.SH。8xxxxx(83/87/88 新三板转板)
        # 与 4xxxxx(430xxx) 同属北交所, 沪深两市无此号段。
        # 号段口径与本模块 market_limit_pct 委托的 app.price_limits 保持一致。
        if s.startswith(("920", "8", "4")):
            return s + ".BJ"
        return s + (".SH" if s.startswith(("6", "9")) else ".SZ")
    return s + ".US"


def exchanges_for(market: str) -> list[str]:
    return list(get_market(market).exchanges)


# ── 交易时段（北京时间）──────────────────────────────────────────────
def _dt_in_session(t: dt_time, session: tuple[dt_time, dt_time]) -> bool:
    start, end = session
    if end > start:  # 同一天内
        return start <= t < end
    # 跨午夜（美股）
    return t >= start or t < end


# 美股交易日以美东 04:00 为日界：盘前 04:00 → 夜盘结束次日 04:00 归属同一交易日。
# 落盘分区 (trade_date)、/intraday 查询、信号「今日」过滤、前端分时轴全部以此为准，
# 不能再各自用北京自然日（北京午夜会把美股盘中切成两天）。
US_TRADE_DAY_START_HOUR = 4


def _to_aware(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(CN_TZ)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=CN_TZ)


def us_trade_date(dt: datetime | None = None) -> date:
    """美股交易日（美东 04:00 日界，即 ET-4h 的日期）。"""
    et = _to_aware(dt).astimezone(US_TZ)
    return (et - timedelta(hours=US_TRADE_DAY_START_HOUR)).date()


def trade_date_of_ms(ts_ms: int | float, symbol: str | None = None) -> date:
    """按标的所属市场口径计算某时间戳的交易日。

    美股 = 美东 04:00 日界；A 股/港股 = 北京时间自然日。
    """
    ts = int(ts_ms)
    if symbol and market_of(str(symbol)) == MARKET_US:
        return us_trade_date(datetime.fromtimestamp(ts / 1000, tz=US_TZ))
    return datetime.fromtimestamp(ts / 1000, tz=CN_TZ).date()


def current_trade_date(symbol: str | None = None, dt: datetime | None = None) -> date:
    """当前该标的所属市场的交易日。"""
    if symbol and market_of(str(symbol)) == MARKET_US:
        return us_trade_date(dt)
    return _to_aware(dt).astimezone(CN_TZ).date()


def is_us_market_open(dt: datetime | None = None) -> bool:
    """美股 24×5 交易时段（含盘前/盘中/盘后/夜盘，美东时间）。

    - 周日 20:00 ET 夜盘开市 → 周一~周四全天 → 周五 20:00 ET 收市
    - 周六休市
    与免费实时行情调度器抓取时段（scheduler._is_us_capture_now）同一口径。
    """
    et = _to_aware(dt).astimezone(US_TZ)
    wd, t = et.weekday(), et.time()
    if wd == 6:  # 周日: 20:00 夜盘开市
        return t >= dt_time(20, 0)
    if wd == 5:  # 周六
        return False
    if wd == 4:  # 周五: 20:00 后周末休市
        return t < dt_time(20, 0)
    return True


def is_trading_now(market: str, dt: datetime | None = None) -> bool:
    """当前是否处于该市场交易时段。

    A股/港股按北京时间交易段判断；美股按 24×5（美东，含盘前/盘后/夜盘），
    夜盘 tick 落盘期间持仓T/超买超卖也能正常评估。
    """
    get_market(market)  # 未知市场抛 ValueError
    if market == MARKET_US:
        return is_us_market_open(dt)
    dt = dt or datetime.now(CN_TZ)
    return any(_dt_in_session(dt.time(), s) for s in get_market(market).sessions)


def is_symbol_trading_now(symbol: str, dt: datetime | None = None) -> bool:
    """当前（北京时间）该标的所属市场是否开市。

    多市场混合报价时不能用一个全局时段开关判断：A 股 15:00 收盘后港股
    仍在交易，若按「任一市场开市」放行整批报价，已收盘 A 股标的也会被
    模块重新评估并推送。这里按 symbol 后缀逐票判断，供各模块回调过滤。
    """
    return is_trading_now(market_of(symbol), dt)


def trading_session_label(market: str) -> str:
    meta = get_market(market)
    parts = []
    for start, end in meta.sessions:
        parts.append(f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')}")
    return " / ".join(parts)


# ── 涨跌停 / 连板（A 股专属）────────────────────────────────────────
def has_limit(market: str) -> bool:
    return get_market(market).has_limit


def market_limit_pct(
    symbol: str,
    name: str | None = None,
    *,
    trade_date: date | None = None,
) -> float | None:
    """市场级涨跌幅上限（百分比）。港美股恒 None（无涨跌停）。

    A 股规则不在此处重复实现, 而是委托 app.price_limits —— 它是全仓库
    涨跌停口径的单一事实源(指标流水线/回测/API 都用它)。此前这里维护了一份
    平行实现, 与 price_limits 有两处口径矛盾:

    1. ST 判定放在板块判定之前无条件返回 5%, 而 price_limits 的口径是
       「仅主板 ST 降到 5%, 创业板/科创板 ST 仍保持 20%」;
    2. 板块前缀用 ("30", "68") 粗匹配, 而 price_limits 精确到
       (300, 301, 688, 689)。

    另外 price_limits 有 MAIN_BOARD_ST_LIMIT_CHANGE_DATE 时间切换(该日之后
    主板 ST 不再降 5%), 这里必须透传 trade_date 才能得到正确结果。
    trade_date 省略时按"当前规则"解释, 即取今日。

    返回百分比(10.0 表示 10%), 与 price_limits 的小数口径(0.10)不同,
    保持本函数原有的百分比约定不变。
    """
    market = market_of(symbol)
    if not has_limit(market):
        return None
    # 延迟导入: price_limits 依赖 numpy/polars, 而本模块是被广泛引用的轻量
    # 元数据注册表, 遵循仓库既有的函数内导入惯例。
    from app.price_limits import is_risk_warning_name, price_limit_pct

    return price_limit_pct(
        symbol,
        trade_date if trade_date is not None else date.today(),
        is_risk_warning=is_risk_warning_name(name),
    ) * 100


# ── 交易费用（回测撮合用）───────────────────────────────────────────
def stamp_tax_for(market: str) -> float:
    return get_market(market).stamp_tax


def stamp_tax_double_sided(market: str) -> bool:
    return get_market(market).stamp_tax_double_sided


def lot_size_for(market: str) -> int:
    return get_market(market).lot_size
