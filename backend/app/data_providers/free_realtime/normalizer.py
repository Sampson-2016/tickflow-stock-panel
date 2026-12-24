"""三家免费实时行情源的标准化逻辑。

每家源的字段映射与单位转换都集中在此，是 provider 层唯一能出现供应商
字段名的地方。上层调度/存储/信号评估只认 FREE_REALTIME_SCHEMA。

关键单位转换（P0 风险点，单测必须覆盖）:
  - 新浪 volume 是"股"，需 /100 转"手"
  - 东财价格字段（f43/f44/f45/f46/f60）是"分"，需 /100 转"元"
  - 东财 f170 涨跌幅是百分数（0.48 表示 0.48%），需 /100 转小数制
  - 新浪/腾讯无现成涨跌幅，需自算 (last-prev_close)/prev_close
  - 新浪返回 GBK 编码，provider 层负责解码后传文本进来
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta

import polars as pl

from app.data_providers.free_realtime.schemas import (
    FREE_REALTIME_SCHEMA,
    empty_realtime_df,
    infer_asset_type,
)
from app.markets import CN_TZ, US_TZ, market_of, normalize_symbol


def _to_float(val, default: float | None = None) -> float | None:
    """安全转 float。None/空串/"--" 返回 default。"""
    if val is None:
        return default
    if isinstance(val, str):
        val = val.strip()
        if val in ("", "--", "---"):
            return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _change_pct(last: float | None, prev_close: float | None) -> float | None:
    """自算涨跌幅（小数制）。prev_close<=0 或缺失返回 None。"""
    if last is None or prev_close is None or prev_close <= 0:
        return None
    return (last - prev_close) / prev_close


def _parse_sina_time(date_str: str, time_str: str) -> tuple[int, date] | None:
    """新浪日期+时间 → (毫秒, 交易日)。

    date_str: "2024-01-02", time_str: "15:00:00"
    """
    if not date_str or not time_str:
        return None
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    dt = dt.replace(tzinfo=CN_TZ)
    return int(dt.timestamp() * 1000), dt.date()


def _parse_tencent_time(ts: str) -> tuple[int, date] | None:
    """腾讯时间戳 → (毫秒, 交易日)。

    ts: "20240102150000"
    """
    if not ts or len(ts) < 14:
        return None
    try:
        dt = datetime.strptime(ts[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    dt = dt.replace(tzinfo=CN_TZ)
    return int(dt.timestamp() * 1000), dt.date()


def _parse_hk_time(date_str: str, time_str: str) -> tuple[int, date] | None:
    """港股 "2026/12/21" + "15:24:47" → (毫秒, 交易日)。"""
    if not date_str or not time_str:
        return None
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return None
    dt = dt.replace(tzinfo=CN_TZ)
    return int(dt.timestamp() * 1000), dt.date()


def _parse_cn_datetime(raw: str) -> datetime | None:
    """新浪美股 f[3] "2026-12-23 16:38:35"（北京时间）→ aware datetime。"""
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
    except ValueError:
        return None


def _parse_sina_us_et(raw: str, ref_dt: datetime) -> datetime | None:
    """新浪美股美东时间 "Dec 23 03:38AM EST" → aware datetime（自动补年份）。"""
    if not raw:
        return None
    tokens = raw.strip().split()
    if len(tokens) < 4:
        return None
    # 去掉 EST/EDT 后缀，用 America/New_York 时区规则解析（自动处理夏令时）
    body = " ".join(tokens[:-1])
    ref_cn = ref_dt.astimezone(CN_TZ) if ref_dt.tzinfo else ref_dt.replace(tzinfo=CN_TZ)
    best: datetime | None = None
    for year in (ref_cn.year - 1, ref_cn.year, ref_cn.year + 1):
        try:
            naive = datetime.strptime(f"{year} {body}", "%Y %b %d %I:%M%p")
        except ValueError:
            return None
        candidate = naive.replace(tzinfo=US_TZ)
        if best is None or abs(candidate - ref_cn) < abs(best - ref_cn):
            best = candidate
    return best


def _us_trade_date(dt_et: datetime) -> date:
    """美股交易日以美东 04:00 为日界（盘前 04:00 至次日 04:00 夜盘）。"""
    from app.markets import us_trade_date

    return us_trade_date(dt_et)


# ── 符号转换 ───────────────────────────────────────────────────
def sina_key_to_symbol(key: str) -> str:
    """sh600000 → 600000.SH；hk02513 / rt_hk02513 → 02513.HK；gb_nvda → NVDA.US。"""
    k = key.lower()
    if k.startswith("rt_hk"):
        return normalize_symbol(f"hk{k[5:]}")
    if k.startswith("hk"):
        return normalize_symbol(k)
    if k.startswith("gb_"):
        return normalize_symbol(k[3:])
    if k.startswith(("sh", "sz", "bj")):
        return f"{k[2:]}.{k[:2].upper()}"
    return key


def project_symbol_to_sina_key(symbol: str) -> str:
    """600000.SH → sh600000；02513.HK → rt_hk02513；NVDA.US → gb_nvda。"""
    code, _, ex = symbol.partition(".")
    market = market_of(symbol)
    if market == "hk":
        return f"rt_hk{code}"
    if market == "us":
        return f"gb_{code.lower()}"
    return f"{ex.lower()}{code}"


def project_symbol_to_tencent_key(symbol: str) -> str:
    """600000.SH → sh600000；02513.HK → hk02513。"""
    code, _, ex = symbol.partition(".")
    if market_of(symbol) == "hk":
        return f"hk{code}"
    return f"{ex.lower()}{code}"


def tencent_key_to_symbol(key: str) -> str:
    """sh600000 → 600000.SH。"""
    return sina_key_to_symbol(key)


def project_symbol_to_eastmoney_secid(symbol: str) -> str:
    """600000.SH → 1.600000；000001.SZ → 0.000001；02513.HK → 116.02513。

    东财 secid 前缀：沪市=1，深市=0，北交所=0，港股=116（实测）。
    """
    code, _, ex = symbol.partition(".")
    if ex == "HK":
        return f"116.{code}"
    if ex == "SH":
        return f"1.{code}"
    if ex in ("SZ", "BJ"):
        return f"0.{code}"
    return f"1.{code}"


# ── 新浪 normalizer ─────────────────────────────────────────────
# var hq_str_sh600000="名称,今开,昨收,最新,最高,最低,买1价,卖1价,成交量(股),成交额,
#   买1量(股),买1价,买2量,买2价,...,买5量,买5价,卖1量,卖1价,...,卖5量,卖5价,日期,时间,状态";
_SINA_RE = re.compile(r'hq_str_((?:rt_)?\w{2,10})="([^"]*)"')

# 新浪字段索引
_SINA_NAME = 0
_SINA_OPEN = 1
_SINA_PREV_CLOSE = 2
_SINA_LAST = 3
_SINA_HIGH = 4
_SINA_LOW = 5
_SINA_BID1_PRICE = 6
_SINA_ASK1_PRICE = 7
_SINA_VOLUME = 8          # 股
_SINA_AMOUNT = 9
_SINA_BID1_VOLUME = 10    # 股（买1量）
_SINA_ASK1_VOLUME = 20    # 股（卖1量，在五档买盘之后）
_SINA_DATE = 30
_SINA_TIME = 31


def normalize_sina_hk(key: str, payload: str, source: str = "sina") -> pl.DataFrame:
    """新浪港股实时 hq_str_rt_hk02513 → 标准 DataFrame。

    港股字段与 A 股完全不同（无五档、成交量为股），不能复用 normalize_sina。
    """
    f = payload.split(",")
    if len(f) < 19:
        return empty_realtime_df()
    ts_result = _parse_hk_time(f[17], f[18])
    ts_ms = ts_result[0] if ts_result else None
    trade_date = ts_result[1] if ts_result else None
    volume_shares = _to_float(f[12])
    change_pct = _to_float(f[8])
    row = {
        "symbol": sina_key_to_symbol(key),
        "name": f[1],
        "asset_type": infer_asset_type(sina_key_to_symbol(key)),
        "last_price": _to_float(f[6]),
        "open": _to_float(f[2]),
        "prev_close": _to_float(f[3]),
        "high": _to_float(f[4]),
        "low": _to_float(f[5]),
        "change_pct": change_pct / 100 if change_pct is not None else None,
        "volume": volume_shares / 100 if volume_shares is not None else None,
        "amount": _to_float(f[11]),
        "bid1_price": _to_float(f[9]),
        "ask1_price": _to_float(f[10]),
        "bid1_volume": None,
        "ask1_volume": None,
        "source": source,
        "ts_ms": ts_ms,
        "trade_date": trade_date,
    }
    return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)


def normalize_sina_us(key: str, payload: str, source: str = "sina") -> pl.DataFrame:
    """新浪美股 hq_str_gb_nvda → 标准 DataFrame。

    新浪美股价 f[1] 为常规时段最新价，f[21] 为盘前/盘后/夜盘最新价，
    f[24]/f[25] 为两者的美东更新时间；取更新时间更晚的一侧作为最新价。
    扩展时段涨跌基准用最近常规收盘价 f[1]，成交量 f[10] 为股需 /100 转手。
    """
    f = payload.split(",")
    if len(f) < 27:
        return empty_realtime_df()
    symbol = sina_key_to_symbol(key)
    cn_dt = _parse_cn_datetime(f[3])
    ref_dt = cn_dt or datetime.now(CN_TZ)
    regular_last = _to_float(f[1])
    ext_last = _to_float(f[21])
    regular_dt = _parse_sina_us_et(f[25], ref_dt)
    ext_dt = _parse_sina_us_et(f[24], ref_dt)

    use_ext = (
        ext_last is not None
        and ext_last > 0
        and ext_dt is not None
        and (regular_dt is None or ext_dt > regular_dt)
    )
    if use_ext:
        last = ext_last
        prev_close = regular_last if regular_last and regular_last > 0 else _to_float(f[26])
        change_pct = _change_pct(last, prev_close)
        event_dt = ext_dt
        trade_date = _us_trade_date(ext_dt)
    else:
        last = regular_last
        if last is None or last <= 0:
            return empty_realtime_df()
        prev_close = _to_float(f[26])
        change_pct = _to_float(f[2])
        change_pct = change_pct / 100 if change_pct is not None else _change_pct(last, prev_close)
        event_dt = regular_dt or cn_dt
        trade_date = _us_trade_date(regular_dt) if regular_dt else (cn_dt.date() if cn_dt else None)

    volume_shares = _to_float(f[10])
    row = {
        "symbol": symbol,
        "name": f[0],
        "asset_type": infer_asset_type(symbol),
        "last_price": last,
        "open": _to_float(f[5]),
        "prev_close": prev_close,
        "high": _to_float(f[6]),
        "low": _to_float(f[7]),
        "change_pct": change_pct,
        "volume": volume_shares / 100 if volume_shares is not None else None,
        "amount": _to_float(f[30]) if len(f) > 30 else None,
        "bid1_price": None,
        "ask1_price": None,
        "bid1_volume": None,
        "ask1_volume": None,
        "source": source,
        "ts_ms": int(event_dt.timestamp() * 1000) if event_dt else None,
        "trade_date": trade_date,
    }
    return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)


def normalize_sina(raw_text: str, source: str = "sina") -> pl.DataFrame:
    """新浪 hq.sinajs.cn 响应 → 标准化 DataFrame。

    输入是 GBK 解码后的文本。成交量字段是"股"，这里 /100 转"手"。
    涨跌幅自算（新浪不返回涨跌幅字段）。
    """
    if not raw_text:
        return empty_realtime_df()
    rows: list[dict] = []
    for m in _SINA_RE.finditer(raw_text):
        key, payload = m.group(1), m.group(2)
        if not payload:
            continue
        if key.lower().startswith("gb_"):
            us_df = normalize_sina_us(key, payload, source)
            if not us_df.is_empty():
                rows.append(us_df.row(0, named=True))
            continue
        if key.lower().startswith(("hk", "rt_hk")):
            hk_df = normalize_sina_hk(key, payload, source)
            if not hk_df.is_empty():
                rows.append(hk_df.row(0, named=True))
            continue
        f = payload.split(",")
        if len(f) < 10:
            continue
        symbol = sina_key_to_symbol(key)
        name = f[_SINA_NAME]
        open_p = _to_float(f[_SINA_OPEN])
        prev_close = _to_float(f[_SINA_PREV_CLOSE])
        last = _to_float(f[_SINA_LAST])
        if last is None or last <= 0:
            continue
        high = _to_float(f[_SINA_HIGH])
        low = _to_float(f[_SINA_LOW])
        bid1_price = _to_float(f[_SINA_BID1_PRICE])
        ask1_price = _to_float(f[_SINA_ASK1_PRICE])
        volume_shares = _to_float(f[_SINA_VOLUME])
        amount = _to_float(f[_SINA_AMOUNT])
        bid1_vol_shares = _to_float(f[_SINA_BID1_VOLUME]) if len(f) > _SINA_BID1_VOLUME else None
        ask1_vol_shares = _to_float(f[_SINA_ASK1_VOLUME]) if len(f) > _SINA_ASK1_VOLUME else None
        date_str = f[_SINA_DATE] if len(f) > _SINA_DATE else ""
        time_str = f[_SINA_TIME] if len(f) > _SINA_TIME else ""
        ts_result = _parse_sina_time(date_str, time_str)
        ts_ms = ts_result[0] if ts_result else None
        trade_date = ts_result[1] if ts_result else None
        # 股 → 手
        volume = volume_shares / 100 if volume_shares is not None else None
        bid1_vol = bid1_vol_shares / 100 if bid1_vol_shares is not None else None
        ask1_vol = ask1_vol_shares / 100 if ask1_vol_shares is not None else None
        rows.append({
            "symbol": symbol,
            "name": name,
            "asset_type": infer_asset_type(symbol),
            "last_price": last,
            "open": open_p,
            "prev_close": prev_close,
            "high": high,
            "low": low,
            "change_pct": _change_pct(last, prev_close),
            "volume": volume,
            "amount": amount,
            "bid1_price": bid1_price,
            "ask1_price": ask1_price,
            "bid1_volume": bid1_vol,
            "ask1_volume": ask1_vol,
            "source": source,
            "ts_ms": ts_ms,
            "trade_date": trade_date,
        })
    if not rows:
        return empty_realtime_df()
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)


# ── 腾讯 normalizer ─────────────────────────────────────────────
# 腾讯 A 股 v_sh600000="市场~名称~代码~最新~昨收~今开~成交量(手)~外盘~内盘~
#   买1价~买1量~买2价~买2量~...~买5价~买5量~卖1价~卖1量~...~卖5价~卖5量~
#   时间戳~涨跌~涨跌幅~最高~最低~价格/成交量(手)/成交额(元)~成交量(手)~成交额(万元)~...";
# 注意：索引 6 是成交量、9/19 是买1/卖1价、30 是时间、33/34 是最高/最低、37 是成交额(万元)。
_TENCENT_RE = re.compile(r'v_(\w{2,10})="([^"]*)"')

# 腾讯字段索引（实测 88 字段 A 股响应）
_TENCENT_NAME = 1
_TENCENT_CODE = 2
_TENCENT_LAST = 3
_TENCENT_PREV_CLOSE = 4
_TENCENT_OPEN = 5
_TENCENT_VOLUME = 6             # 手
_TENCENT_BID1_PRICE = 9
_TENCENT_BID1_VOLUME = 10       # 手（买1量）
_TENCENT_ASK1_PRICE = 19
_TENCENT_ASK1_VOLUME = 20       # 手（卖1量，在五档买盘之后）
_TENCENT_TIME = 30              # "20240102150000"
_TENCENT_HIGH = 33
_TENCENT_LOW = 34
_TENCENT_TURNOVER_RAW = 35      # "最新/成交量(手)/成交额(元)"
_TENCENT_AMOUNT_WAN = 37        # 成交额（万元）


def normalize_tencent_hk(key: str, payload: str, source: str = "tencent") -> pl.DataFrame:
    """腾讯港股 v_hk02513 → 标准 DataFrame。

    港股字段与 A 股偏移不同，成交量为股，涨跌幅字段是百分数。
    """
    f = payload.split("~")
    if len(f) < 38:
        return empty_realtime_df()
    symbol = tencent_key_to_symbol(key)
    ts_result = _parse_hk_time(f[30], "")
    # 腾讯港股时间是 "2026/12/21 15:09:36"，直接解析完整字符串更稳。
    try:
        dt = datetime.strptime(f[30], "%Y/%m/%d %H:%M:%S").replace(tzinfo=CN_TZ)
        ts_result = (int(dt.timestamp() * 1000), dt.date())
    except (ValueError, TypeError):
        pass
    volume_shares = _to_float(f[6])
    change_pct = _to_float(f[32])
    row = {
        "symbol": symbol,
        "name": f[1],
        "asset_type": infer_asset_type(symbol),
        "last_price": _to_float(f[3]),
        "open": _to_float(f[5]),
        "prev_close": _to_float(f[4]),
        "high": _to_float(f[33]),
        "low": _to_float(f[34]),
        "change_pct": change_pct / 100 if change_pct is not None else None,
        "volume": volume_shares / 100 if volume_shares is not None else None,
        "amount": _to_float(f[37]),
        "bid1_price": _to_float(f[9]),
        "ask1_price": _to_float(f[10]),
        "bid1_volume": None,
        "ask1_volume": None,
        "source": source,
        "ts_ms": ts_result[0] if ts_result else None,
        "trade_date": ts_result[1] if ts_result else None,
    }
    return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)


def normalize_tencent(raw_text: str, source: str = "tencent") -> pl.DataFrame:
    """腾讯 qt.gtimg.cn 响应 → 标准化 DataFrame。

    输入是 UTF-8 文本。成交量字段已是"手"，无需转换。
    涨跌幅自算（腾讯不直接返回涨跌幅）。
    """
    if not raw_text:
        return empty_realtime_df()
    rows: list[dict] = []
    for m in _TENCENT_RE.finditer(raw_text):
        key, payload = m.group(1), m.group(2)
        if not payload:
            continue
        if key.lower().startswith("hk"):
            hk_df = normalize_tencent_hk(key, payload, source)
            if not hk_df.is_empty():
                rows.append(hk_df.row(0, named=True))
            continue
        f = payload.split("~")
        if len(f) <= _TENCENT_LOW:
            continue
        symbol = tencent_key_to_symbol(key)
        name = f[_TENCENT_NAME]
        last = _to_float(f[_TENCENT_LAST])
        if last is None or last <= 0:
            continue
        prev_close = _to_float(f[_TENCENT_PREV_CLOSE])
        open_p = _to_float(f[_TENCENT_OPEN])
        high = _to_float(f[_TENCENT_HIGH])
        low = _to_float(f[_TENCENT_LOW])
        bid1_price = _to_float(f[_TENCENT_BID1_PRICE])
        ask1_price = _to_float(f[_TENCENT_ASK1_PRICE])
        volume = _to_float(f[_TENCENT_VOLUME])          # 手
        amount = None
        if len(f) > _TENCENT_AMOUNT_WAN:
            amount_wan = _to_float(f[_TENCENT_AMOUNT_WAN])
            if amount_wan is not None:
                amount = amount_wan * 10000
        if amount is None and len(f) > _TENCENT_TURNOVER_RAW:
            parts = f[_TENCENT_TURNOVER_RAW].split("/")
            if len(parts) >= 3:
                amount = _to_float(parts[2])
        bid1_vol = _to_float(f[_TENCENT_BID1_VOLUME]) if len(f) > _TENCENT_BID1_VOLUME else None
        ask1_vol = _to_float(f[_TENCENT_ASK1_VOLUME]) if len(f) > _TENCENT_ASK1_VOLUME else None
        time_str = f[_TENCENT_TIME] if len(f) > _TENCENT_TIME else ""
        ts_result = _parse_tencent_time(time_str)
        ts_ms = ts_result[0] if ts_result else None
        trade_date = ts_result[1] if ts_result else None
        rows.append({
            "symbol": symbol,
            "name": name,
            "asset_type": infer_asset_type(symbol),
            "last_price": last,
            "open": open_p,
            "prev_close": prev_close,
            "high": high,
            "low": low,
            "change_pct": _change_pct(last, prev_close),
            "volume": volume,
            "amount": amount,
            "bid1_price": bid1_price,
            "ask1_price": ask1_price,
            "bid1_volume": bid1_vol,
            "ask1_volume": ask1_vol,
            "source": source,
            "ts_ms": ts_ms,
            "trade_date": trade_date,
        })
    if not rows:
        return empty_realtime_df()
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)


# ── 东财 normalizer ─────────────────────────────────────────────
# push2.eastmoney.com 返回 JSON，价格字段是"分"（整数），需 /100 转元。
# f170 涨跌幅是百分数（0.48 表示 0.48%），需 /100 转小数制。

# 东财字段名
_EM_F_LAST = "f43"          # 最新价（分）
_EM_F_HIGH = "f44"           # 最高（分）
_EM_F_LOW = "f45"            # 最低（分）
_EM_F_OPEN = "f46"           # 今开（分）
_EM_F_VOLUME = "f47"         # 成交量（手）
_EM_F_AMOUNT = "f48"         # 成交额（元）
_EM_F_CODE = "f57"           # 代码
_EM_F_NAME = "f58"           # 名称
_EM_F_PREV_CLOSE = "f60"     # 昨收（分）
_EM_F_CHANGE_PCT = "f170"   # 涨跌幅（百分数）
_EM_F_BID1_VOLUME = "f19"   # 买1量（手）
_EM_F_BID1_PRICE = "f20"     # 买1价（分）
_EM_F_ASK1_VOLUME = "f17"   # 卖1量（手）
_EM_F_ASK1_PRICE = "f18"     # 卖1价（分）
# f86 市场代码（1=沪，0=深），不稳定，这里不依赖


def _em_price_to_yuan(val, default: float | None = None) -> float | None:
    """东财价格字段（分）→ 元。"""
    f = _to_float(val, default=None)
    if f is None:
        return default
    return f / 100


def _em_change_pct(val, last, prev_close, default: float | None = None) -> float | None:
    """东财涨跌幅优先用 f170，缺失则自算。

    f170 是百分数（0.48 = 0.48%），需 /100 转小数制。
    """
    f = _to_float(val, default=None)
    if f is not None:
        return f / 100
    return _change_pct(last, prev_close) if default is None else default


def _em_build_row(item: dict, symbol: str, source: str) -> dict:
    """单条东财数据 → 标准化 row dict。"""
    last = _em_price_to_yuan(item.get(_EM_F_LAST))
    prev_close = _em_price_to_yuan(item.get(_EM_F_PREV_CLOSE))
    return {
        "symbol": symbol,
        "name": item.get(_EM_F_NAME) or symbol,
        "asset_type": infer_asset_type(symbol),
        "last_price": last,
        "open": _em_price_to_yuan(item.get(_EM_F_OPEN)),
        "prev_close": prev_close,
        "high": _em_price_to_yuan(item.get(_EM_F_HIGH)),
        "low": _em_price_to_yuan(item.get(_EM_F_LOW)),
        "change_pct": _em_change_pct(item.get(_EM_F_CHANGE_PCT), last, prev_close),
        "volume": _to_float(item.get(_EM_F_VOLUME)),      # 手
        "amount": _to_float(item.get(_EM_F_AMOUNT)),      # 元
        "bid1_price": _em_price_to_yuan(item.get(_EM_F_BID1_PRICE)),
        "ask1_price": _em_price_to_yuan(item.get(_EM_F_ASK1_PRICE)),
        "bid1_volume": _to_float(item.get(_EM_F_BID1_VOLUME)),   # 手
        "ask1_volume": _to_float(item.get(_EM_F_ASK1_VOLUME)),  # 手
        "source": source,
        "ts_ms": None,   # 东财单只接口无稳定时间戳，由 provider 层填充
        "trade_date": None,
    }


def normalize_eastmoney(
    raw_json: dict | str,
    secid_map: dict[str, str],
    source: str = "eastmoney",
) -> pl.DataFrame:
    """东财 push2 响应 → 标准化 DataFrame。

    Args:
        raw_json: 东财返回的 JSON（dict 或字符串）。
        secid_map: secid → 项目 symbol 映射，由 provider 层构建。

    支持两种返回结构:
      - 单只: {"rc":0, "data": {"f43":..., "f57":"600000", ...}}
      - 批量: {"rc":0, "data": {"diff": [{"f43":..., "f57":"600000", ...}, ...]}}
    """
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError):
            return empty_realtime_df()
    if not isinstance(raw_json, dict):
        return empty_realtime_df()

    data = raw_json.get("data")
    if not isinstance(data, dict):
        return empty_realtime_df()

    rows: list[dict] = []

    def _resolve_symbol(item: dict) -> str | None:
        """从 item 找出 secid 并映射到 symbol，回退用 f57+启发。"""
        # 优先用 secid_map 反查；item 里 secid 不一定返回，靠 provider 顺序对齐。
        code = item.get(_EM_F_CODE)
        if not code:
            return None
        # secid_map 是 {"1.600000": "600000.SH", ...}
        # item 里通常不含 secid 字段，靠 f57 + 在 secid_map 里查 code 后缀
        for secid, sym in secid_map.items():
            if secid.split(".")[-1] == code:
                return sym
        # 兜底：用代码 + 市场启发（不推荐，仅最后手段）
        return None

    diff = data.get("diff")
    if isinstance(diff, list):
        # 批量
        for item in diff:
            if not isinstance(item, dict):
                continue
            symbol = _resolve_symbol(item)
            if not symbol:
                continue
            rows.append(_em_build_row(item, symbol, source))
    elif isinstance(data, dict) and _EM_F_CODE in data:
        # 单只
        symbol = _resolve_symbol(data)
        if symbol:
            rows.append(_em_build_row(data, symbol, source))
    else:
        # data 是 {secid: {...}} 的批量变体（部分接口）
        for secid, item in data.items():
            if secid in ("diff",) or not isinstance(item, dict):
                continue
            symbol = secid_map.get(secid)
            if not symbol:
                continue
            rows.append(_em_build_row(item, symbol, source))

    if not rows:
        return empty_realtime_df()
    return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)


def normalize_eastmoney_hk(
    raw_json: dict | str,
    symbol: str,
    source: str = "eastmoney",
) -> pl.DataFrame:
    """东财港股单只 stock/get → 标准 DataFrame。

    ulist.np 对港股 secid=116.* 的字段口径与 A 股不同，实测 stock/get 才返回
    正确的最新价/昨收/成交量；且 fltt=2 下港股价格已是元（A 股 ulist 返回分）。
    """
    if isinstance(raw_json, str):
        try:
            raw_json = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError):
            return empty_realtime_df()
    data = raw_json.get("data") if isinstance(raw_json, dict) else None
    if not isinstance(data, dict) or "f43" not in data:
        return empty_realtime_df()

    last = _to_float(data.get(_EM_F_LAST))
    prev_close = _to_float(data.get(_EM_F_PREV_CLOSE))
    volume_shares = _to_float(data.get(_EM_F_VOLUME))
    ts_sec = _to_float(data.get("f86"))
    ts_ms = int(ts_sec * 1000) if ts_sec else None
    trade_date = None
    if ts_sec:
        try:
            trade_date = datetime.fromtimestamp(ts_sec, CN_TZ).date()
        except (ValueError, OSError, OverflowError):
            trade_date = None

    row = {
        "symbol": symbol,
        "name": data.get(_EM_F_NAME) or symbol,
        "asset_type": infer_asset_type(symbol),
        "last_price": last,
        "open": _to_float(data.get(_EM_F_OPEN)),
        "prev_close": prev_close,
        "high": _to_float(data.get(_EM_F_HIGH)),
        "low": _to_float(data.get(_EM_F_LOW)),
        "change_pct": _em_change_pct(data.get(_EM_F_CHANGE_PCT), last, prev_close),
        "volume": volume_shares / 100 if volume_shares is not None else None,
        "amount": _to_float(data.get(_EM_F_AMOUNT)),
        "bid1_price": None,
        "ask1_price": None,
        "bid1_volume": None,
        "ask1_volume": None,
        "source": source,
        "ts_ms": ts_ms,
        "trade_date": trade_date,
    }
    return pl.DataFrame([row], schema=FREE_REALTIME_SCHEMA)
