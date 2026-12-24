"""真实分时回放数据源。

东财 push2his 在部分网络环境不可达 (RemoteDisconnected), 实测可用的免费源:
  - 腾讯 ifzq mkline m1/m5/m15: [ts(YYYYMMDDHHMM), open, close, high, low, vol(手), ...]
    m1 单次上限 800 根 (~3.3 交易日), m5 ~17 天, m15 ~50 天; volume 单位=手 (已验证=日总手)
  - 新浪 CN_MarketDataService.getKLineData scale=1/5: datalen 上限 ~1000 根
    scale=5 ≈21 交易日; volume 单位=股, amount 单位=元 (均已验证)

按回放日期自动选粒度: A 股 近 3 日 → 腾讯 1 分钟; 近 21 日 → 新浪 5 分钟; 更早 → 腾讯 15 分钟。
港股优先东财 push2his 港股 K 线 (secid=116.*, 1 → 5 → 15 分钟回退);
东财不可达时兜底腾讯港股分钟分时: minute/query 仅当前交易日,
day/query 覆盖最近 5 个交易日 (历史日期回放主源)。
结果按 (symbol, date) 落盘缓存 user_data/replay_cache/。

bar 结构: {m(当日分钟序号, bar 结束时刻), span(覆盖分钟数), o, c, h, l, v(手), amt(元)}
"""
from __future__ import annotations

import json
import logging
import urllib.request
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path

from app.markets import CN_TZ, US_TZ

logger = logging.getLogger(__name__)

_TENCENT_UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Referer": "https://gu.qq.com/",
}
_SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Referer": "https://finance.sina.com.cn/",
}
_EASTMONEY_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Referer": "https://quote.eastmoney.com/",
}
_A_MORNING_OPEN_MIN = 9 * 60 + 30  # 09:30
# 粒度来源链: (source, 粒度分钟, 拉取条数)
_SOURCE_TENCENT_M1 = ("tencent", 1, 800)
_SOURCE_SINA_M5 = ("sina", 5, 1000)
_SOURCE_TENCENT_M15 = ("tencent", 15, 800)
# 原始行情内存缓存: (symbol, tag) -> (expire_ts, bars)
_raw_cache: dict[tuple, tuple] = {}
_RAW_CACHE_TTL = 900.0
# 可用日期列表内存缓存: symbol -> (expire_ts, dates)
_dates_cache: dict[str, tuple] = {}
_DATES_CACHE_TTL = 3600.0
# 可用日期列表磁盘缓存 TTL (重启后也尽量避免重复拉取日期列表)
_DATES_META_TTL = 12 * 3600.0


def _cache_dir() -> Path:
    from app.config import settings

    d = settings.data_dir / "user_data" / "replay_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _market_symbol(symbol: str) -> str:
    """600000.SH → sh600000; 000001.SZ → sz000001; 其他市场返回空串 (不支持)。"""
    code, _, ex = symbol.partition(".")
    if ex == "SH":
        return f"sh{code}"
    if ex == "SZ":
        return f"sz{code}"
    return ""


def _is_hk_symbol(symbol: str) -> bool:
    return symbol.strip().upper().endswith(".HK")


def _is_us_symbol(symbol: str) -> bool:
    return symbol.strip().upper().endswith(".US")


def _eastmoney_secid(symbol: str) -> str:
    """02513.HK → 116.02513 (东财港股 secid)。"""
    code, _, _ = symbol.strip().upper().partition(".")
    return f"116.{code}"


def _eastmoney_us_kline(symbol: str, span_min: int, count: int) -> list[str]:
    """东财美股 K 线（按 105/106/107 顺序探测市场号；时间列为北京时间）。"""
    now_ts = datetime.now().timestamp()
    tag = f"emus{span_min}"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    if not _is_us_symbol(symbol):
        return []
    code = symbol.strip().upper().partition(".")[0]
    rows: list = []
    for market in (105, 106, 107):
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={market}.{code}&klt={span_min}&fqt=1&lmt={count}&end=20500101"
            "&fields1=f1,f2,f3,f4,f5,f6"
            "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
        )
        req = urllib.request.Request(url, headers=_EASTMONEY_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            logger.debug("eastmoney us kline %s market=%s failed: %s", symbol, market, e)
            continue
        data = raw.get("data") if isinstance(raw, dict) else None
        got = data.get("klines") if isinstance(data, dict) else None
        if isinstance(got, list) and got:
            rows = got
            break
    _raw_cache[(symbol, tag)] = (now_ts + _RAW_CACHE_TTL, rows)
    return rows


# ── 原始拉取 (带内存缓存) ─────────────────────────────────────


def _tencent_mkline(symbol: str, klt: str, count: int) -> list[list]:
    """腾讯 mkline 原始 bar 列表 (内存缓存 15 分钟)。"""
    now_ts = datetime.now().timestamp()
    cached = _raw_cache.get((symbol, klt))
    if cached and now_ts < cached[0]:
        return cached[1]
    msym = _market_symbol(symbol)
    if not msym:
        return []
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={msym},{klt},,{count}"
    req = urllib.request.Request(url, headers=_TENCENT_UA_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    bars = ((raw.get("data") or {}).get(msym) or {}).get(klt) or []
    _raw_cache[(symbol, klt)] = (now_ts + _RAW_CACHE_TTL, bars)
    return bars


def _eastmoney_hk_kline(symbol: str, span_min: int, count: int) -> list[str]:
    """东财港股 K 线原始行列表 (内存缓存 15 分钟)。

    行格式: "YYYY-MM-DD HH:MM,开,收,高,低,量(股),额(元),振幅"。
    klt=1 仅返回当日 ~330 根; klt=5/15 可覆盖更早交易日。
    """
    now_ts = datetime.now().timestamp()
    tag = f"em{span_min}"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    if not _is_hk_symbol(symbol):
        return []
    secid = _eastmoney_secid(symbol)
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid={secid}&klt={span_min}&fqt=1&lmt={count}&end=20500101"
        "&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
    )
    req = urllib.request.Request(url, headers=_EASTMONEY_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    data = raw.get("data") if isinstance(raw, dict) else None
    rows = data.get("klines") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        rows = []
    _raw_cache[(symbol, tag)] = (now_ts + _RAW_CACHE_TTL, rows)
    return rows


def _tencent_hk_minute(symbol: str) -> dict | None:
    """腾讯港股当日分钟分时 (东财不可达时的兜底; 仅覆盖当前交易日)。"""
    now_ts = datetime.now().timestamp()
    tag = "hkminute"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    if not _is_hk_symbol(symbol):
        return None
    code = symbol.strip().upper().partition(".")[0]
    key = f"hk{code}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={key}"
    req = urllib.request.Request(url, headers=_TENCENT_UA_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    container = ((raw.get("data") or {}).get(key) or {}) if isinstance(raw, dict) else {}
    inner = container.get("data") if isinstance(container, dict) else None
    rows = inner.get("data") if isinstance(inner, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    date_raw = str(inner.get("date") or "")
    if len(date_raw) == 8:
        date_str = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:]}"
    else:
        qt_holder = container.get("qt") if isinstance(container, dict) else None
        qt_list = qt_holder.get(key) if isinstance(qt_holder, dict) else qt_holder
        time_raw = str(qt_list[30]) if isinstance(qt_list, list) and len(qt_list) > 30 else ""
        date_str = time_raw[:10].replace("/", "-")
    qt_holder = container.get("qt") if isinstance(container, dict) else None
    qt_list = qt_holder.get(key) if isinstance(qt_holder, dict) else qt_holder
    payload = {
        "date": date_str,
        "qt": qt_list if isinstance(qt_list, list) else [],
        "rows": rows,
    }
    _raw_cache[(symbol, tag)] = (now_ts + _RAW_CACHE_TTL, payload)
    return payload


def _tencent_us_minute(symbol: str) -> dict | None:
    """腾讯美股当日分钟分时 (usMinute/query; 覆盖常规时段 09:30 起, 当前交易日)。

    行格式 "HHMM price cum_volume_shares": 美东时间(分钟尾标签)、价格、当日累计量(股)。
    仅在常规时段有数据 (无盘前/盘后), 用于补齐新加入美股的 09:30 开盘前缀。
    """
    now_ts = datetime.now().timestamp()
    tag = "usminute"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    if not _is_us_symbol(symbol):
        return None
    code = symbol.strip().upper().partition(".")[0]
    key = f"us{code}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code={key}"
    req = urllib.request.Request(url, headers=_TENCENT_UA_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    container = ((raw.get("data") or {}).get(key) or {}) if isinstance(raw, dict) else {}
    inner = container.get("data") if isinstance(container, dict) else None
    rows = inner.get("data") if isinstance(inner, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    date_raw = str(inner.get("date") or "")
    date_str = (
        f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:]}" if len(date_raw) == 8 else ""
    )
    qt_holder = container.get("qt") if isinstance(container, dict) else None
    qt_list = qt_holder.get(key) if isinstance(qt_holder, dict) else qt_holder
    payload = {
        "date": date_str,
        "qt": qt_list if isinstance(qt_list, list) else [],
        "rows": rows,
    }
    # 盘中分钟在变, 缓存只留 60 秒
    _raw_cache[(symbol, tag)] = (now_ts + 60.0, payload)
    return payload


def _tencent_hk_days(symbol: str) -> dict[str, dict]:
    """腾讯港股最近 5 个交易日分钟分时 (day/query, 含历史日期)。

    返回 {date_str: {"prec": 昨收, "rows": 原始分钟行}}。
    """
    now_ts = datetime.now().timestamp()
    tag = "hkdays"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    if not _is_hk_symbol(symbol):
        return {}
    code = symbol.strip().upper().partition(".")[0]
    key = f"hk{code}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={key}"
    req = urllib.request.Request(url, headers=_TENCENT_UA_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    container = ((raw.get("data") or {}).get(key) or {}) if isinstance(raw, dict) else {}
    items = container.get("data") if isinstance(container, dict) else None
    out: dict[str, dict] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            date_raw = str(item.get("date") or "")
            rows = item.get("data")
            if len(date_raw) != 8 or not isinstance(rows, list) or not rows:
                continue
            date_str = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:]}"
            out[date_str] = {"prec": item.get("prec"), "rows": rows}
    _raw_cache[(symbol, tag)] = (now_ts + _RAW_CACHE_TTL, out)
    return out


def _sina_kline(symbol: str, scale: int, datalen: int) -> list[dict]:
    """新浪 getKLineData 原始 bar 列表 (内存缓存 15 分钟)。"""
    now_ts = datetime.now().timestamp()
    tag = f"sina{scale}"
    cached = _raw_cache.get((symbol, tag))
    if cached and now_ts < cached[0]:
        return cached[1]
    msym = _market_symbol(symbol)
    if not msym:
        return []
    url = (
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData"
        f"?symbol={msym}&scale={scale}&ma=no&datalen={datalen}"
    )
    req = urllib.request.Request(url, headers=_SINA_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        txt = resp.read().decode("utf-8")
    if "[" not in txt:
        logger.warning("sina kline 反爬/空响应: %s scale=%s", symbol, scale)
        return []
    rows = json.loads(txt[txt.index("["): txt.rindex("]") + 1])
    _raw_cache[(symbol, tag)] = (now_ts + _RAW_CACHE_TTL, rows)
    return rows


# ── 纯函数解析 (可离线测试) ───────────────────────────────────


def _parse_day_from_bars(unified: list[dict], date_str: str,
                         default_span: int) -> dict:
    """归一化 bar 列表 → day 结构 {date, pre_close, bars, source}。

    输入 bar 统一为 {dt(datetime), o, c, h, l, v(手), amt(元), source};
    本函数过滤目标日、按结束时刻定 m、推导 span 与 prev_close (前一交易日末根收盘)。
    """
    bars_all = sorted(unified, key=lambda b: b["dt"])
    day_bars: list[dict] = []
    for b in bars_all:
        if b["dt"].strftime("%Y-%m-%d") != date_str:
            continue
        m = b["dt"].hour * 60 + b["dt"].minute
        day_bars.append({
            "m": m, "o": b["o"], "c": b["c"], "h": b["h"], "l": b["l"],
            "v": b["v"], "amt": b["amt"],
        })
        if len(day_bars) >= 400:
            break
    if not day_bars:
        return {"date": date_str, "pre_close": None, "bars": [], "source": ""}
    # span: 与上一根的间隔 (跨日/异常大间隔用 default)
    for i, bar in enumerate(day_bars):
        span = (
            bar["m"] - _A_MORNING_OPEN_MIN if i == 0
            else bar["m"] - day_bars[i - 1]["m"]
        )
        bar["span"] = span if 0 < span <= 30 else default_span
    # prev_close: 前一交易日末根收盘 (同一窗口内的更早日期)
    prev_dates = sorted({b["dt"].strftime("%Y-%m-%d") for b in bars_all
                         if b["dt"].strftime("%Y-%m-%d") < date_str})
    pre_close = None
    if prev_dates:
        prev_last = [b for b in bars_all
                     if b["dt"].strftime("%Y-%m-%d") == prev_dates[-1]]
        if prev_last:
            pre_close = prev_last[-1]["c"]
    return {"date": date_str, "pre_close": pre_close, "bars": day_bars,
            "source": unified[0].get("source", "") if unified else ""}


def parse_tencent_mkline(raw_bars: list[list], date_str: str,
                         span_min: int) -> dict:
    """腾讯 mkline → day 结构。bar: [ts(YYYYMMDDHHMM), open, close, high, low, vol(手), ...]。

    腾讯未提供分钟成交额, 用 (o+c+h+l)/4 × vol × 100 近似 —— VWAP 误差 ~0.1%,
    对 VWAP 回归/真量比等阈值型策略无实质影响。
    """
    unified: list[dict] = []
    for b in raw_bars:
        try:
            dt = datetime.strptime(str(b[0]), "%Y%m%d%H%M").replace(tzinfo=CN_TZ)
            o, c, h, low = float(b[1]), float(b[2]), float(b[3]), float(b[4])
            v = float(b[5])
            unified.append({
                "dt": dt, "o": o, "c": c, "h": h, "l": low, "v": v,
                "amt": (o + c + h + low) / 4.0 * v * 100.0, "source": "tencent",
            })
        except (ValueError, TypeError, IndexError):
            continue
    return _parse_day_from_bars(unified, date_str, span_min)


def _us_day_start_et(date_str: str) -> datetime:
    """美股交易日 D 的起点: 美东 D 04:00（ET 04:00 日界）。"""
    return datetime.combine(date.fromisoformat(date_str), dt_time(4, 0), tzinfo=US_TZ)


def _us_day_from_bars(bars: list[dict], date_str: str,
                      pre_close: float | None, source: str) -> dict:
    """美股 day 结构: bar.m 为相对 ET 04:00 日界的「结束分钟」(1..1440)。

    全时段（盘前/盘中/盘后/夜盘）共 1440 根/分钟，跨 ET 日界不换日，
    与前端 usDays 连续轴、mock._replay_row 的相对分钟口径一致。
    """
    uniq: dict[int, dict] = {}
    for b in bars:
        m = int(b["m"])
        if m < 1 or m > 1440:
            continue
        uniq[m] = {**b, "m": m}
    out = [uniq[k] for k in sorted(uniq)]
    for i, bar in enumerate(out):
        prev_m = out[i - 1]["m"] if i > 0 else 0
        span = bar["m"] - prev_m
        bar["span"] = span if 0 < span <= 30 else 1
    return {"date": date_str, "pre_close": pre_close, "bars": out, "source": source}


def parse_eastmoney_us_kline(rows: list, date_str: str, span_min: int) -> dict:
    """东财美股 K 线（北京时间）→ 美东全时段 day 结构。

    东财一般只返回常规时段；是否过滤时段交给调用方/前端，这里不再一刀切丢弃，
    统一按「相对 ET 04:00 日界的结束分钟」落位，与本地 tick 聚合口径一致。
    """
    start_et = _us_day_start_et(date_str)
    end_et = start_et + timedelta(days=1)
    bars: list[dict] = []
    for row in rows:
        try:
            parts = str(row).split(",")
            dt_cn = datetime.strptime(parts[0].strip(), "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
            dt_et = dt_cn.astimezone(US_TZ)
            if not (start_et <= dt_et < end_et):
                continue
            rel_end = int((dt_et - start_et).total_seconds() // 60)
            if rel_end <= 0:
                rel_end = 1
            bars.append({
                "m": rel_end,
                "o": float(parts[1]), "c": float(parts[2]),
                "h": float(parts[3]), "l": float(parts[4]),
                "v": float(parts[5]) / 100.0, "amt": float(parts[6]),
            })
        except (ValueError, TypeError, IndexError):
            continue
    pre_close = _eastmoney_last_close_before(rows, date_str)
    return _us_day_from_bars(bars, date_str, pre_close, "eastmoney_us")


def parse_tencent_us_minute(payload: dict | None, date_str: str) -> dict:
    """腾讯美股当日分钟分时 → day 结构 (仅常规时段 09:30 起)。

    HHMM 为美东时间且是分钟结束边界; 累计量单位股 → 差分得分钟量(手)。
    腾讯不提供分钟成交额, 用分钟价 × 分钟量近似 (误差 ~0.1%, 对均价线/VWAP 足够)。
    """
    if not payload or payload.get("date") != date_str:
        return {"date": date_str, "pre_close": None, "bars": [], "source": ""}
    start_et = _us_day_start_et(date_str)
    day_date = date.fromisoformat(date_str)
    bars: list[dict] = []
    prev_price: float | None = None
    prev_cum = 0.0
    for row in payload.get("rows") or []:
        try:
            parts = str(row).split()
            hhmm = parts[0]
            if len(hhmm) != 4:
                continue
            p = float(parts[1])
            cum_sh = float(parts[2])
        except (ValueError, TypeError, IndexError):
            continue
        if p <= 0:
            continue
        hh, mm = int(hhmm[:2]), int(hhmm[2:])
        if hh > 23 or mm > 59:
            continue
        dt_et = datetime.combine(day_date, dt_time(hh, mm)).replace(tzinfo=US_TZ)
        rel_end = int((dt_et - start_et).total_seconds() // 60)
        if rel_end <= 0 or rel_end > 1440:
            continue
        dv_sh = max(0.0, cum_sh - prev_cum)
        prev_cum = max(prev_cum, cum_sh)
        o = prev_price if prev_price is not None else p
        bars.append({
            "m": rel_end,
            "o": o, "c": p, "h": max(o, p), "l": min(o, p),
            "v": dv_sh / 100.0,
            "amt": p * dv_sh,
        })
        prev_price = p
    pre_close: float | None = None
    qt = payload.get("qt") or []
    if isinstance(qt, list) and len(qt) > 4:
        try:
            pc = float(qt[4])
            if pc > 0:
                pre_close = pc
        except (TypeError, ValueError):
            pre_close = None
    return _us_day_from_bars(bars, date_str, pre_close, "tencent_us_minute")


def _us_tencent_merged_day(symbol: str, date_str: str) -> dict | None:
    """美股当日 day 结构: 本地实时落盘与腾讯分钟分时按分钟合并。

    本地落盘覆盖全时段 (盘前/盘中/盘后) 但从标的被订阅的时刻才开始;
    腾讯分时提供 09:30 开盘起的常规时段分钟, 用来补齐盘中新加标的的开盘前缀。
    同一分钟两者都有时以本地实时落盘为准 (OHLC/量额更精确)。
    """
    local = _local_realtime_day(symbol, date_str)
    ext: dict | None = None
    try:
        parsed = parse_tencent_us_minute(_tencent_us_minute(symbol), date_str)
        if parsed.get("bars"):
            ext = parsed
    except Exception as e:  # noqa: BLE001
        logger.debug("tencent us minute fetch failed for %s %s: %s", symbol, date_str, e)
    if local and ext:
        merged: dict[int, dict] = {int(b["m"]): b for b in ext["bars"]}
        merged.update({int(b["m"]): b for b in local["bars"]})
        pre_close = local.get("pre_close") or ext.get("pre_close")
        return _us_day_from_bars(
            list(merged.values()), date_str, pre_close,
            "tencent_us_minute+free_realtime",
        )
    return local or ext


def _local_realtime_day(symbol: str, date_str: str) -> dict | None:
    """用本地 free_realtime 真实落盘 tick 聚合出美股全时段分钟 bar。

    落盘分区即 ET 04:00 日界（trade_date=D 覆盖 ET D 04:00 → D+1 04:00），
    含盘前/盘中/盘后/夜盘，是 mock 全时段回放的首选源（东财只有常规时段）。
    """
    try:
        import polars as pl

        from app.config import settings

        path = (
            settings.data_dir / "user_data" / "free_realtime" / "real" / date_str
            / f"{symbol.strip().upper()}.parquet"
        )
        if not path.exists():
            return None
        df = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.debug("local realtime replay read failed %s %s: %s", symbol, date_str, e)
        return None
    if df.is_empty() or "ts_ms" not in df.columns or "last_price" not in df.columns:
        return None
    try:
        cols = [c for c in ("ts_ms", "last_price", "volume", "amount", "prev_close") if c in df.columns]
        rows = df.select(cols).sort("ts_ms").to_dicts()
    except Exception:  # noqa: BLE001
        return None
    start_et = _us_day_start_et(date_str)
    end_et = start_et + timedelta(days=1)
    # rel 分钟桶: key = 分钟相对日界起点 (0..1439)
    buckets: dict[int, dict] = {}
    prev_vol: float | None = None
    prev_amt: float | None = None
    prev_close: float | None = None
    for r in rows:
        ts = int(r.get("ts_ms") or 0)
        if ts <= 0:
            continue
        et = datetime.fromtimestamp(ts / 1000, US_TZ)
        if not (start_et <= et < end_et):
            continue
        price = float(r.get("last_price") or 0)
        if price <= 0:
            continue
        if prev_close is None:
            pc = r.get("prev_close")
            try:
                if pc is not None and float(pc) > 0:
                    prev_close = float(pc)
            except (TypeError, ValueError):
                pass
        vol = float(r.get("volume") or 0)
        amt = float(r.get("amount") or 0)
        if prev_vol is None:
            # 首条快照只作为基数（累计量含盘前残留），不整笔计入首分钟成交量
            dv, da = 0.0, 0.0
        else:
            dv = vol - prev_vol if vol >= prev_vol else 0.0
            da = amt - prev_amt if amt >= prev_amt else 0.0
        prev_vol, prev_amt = vol, amt
        rel = int((et - start_et).total_seconds() // 60)
        b = buckets.get(rel)
        if b is None:
            buckets[rel] = {
                "m": rel + 1, "o": price, "c": price, "h": price, "l": price,
                "v": dv, "amt": da,
            }
        else:
            b["c"] = price
            if price > b["h"]:
                b["h"] = price
            if price < b["l"]:
                b["l"] = price
            b["v"] += dv
            b["amt"] += da
    if not buckets:
        return None
    day = _us_day_from_bars(list(buckets.values()), date_str, prev_close, "free_realtime")
    return day if day["bars"] else None


def _local_realtime_dates(symbol: str) -> list[str]:
    """本地 free_realtime/real 分区中该标的有数据的交易日（降序）。"""
    try:
        from app.config import settings

        root = settings.data_dir / "user_data" / "free_realtime" / "real"
        if not root.exists():
            return []
        out: list[str] = []
        for sub in root.iterdir():
            if not sub.is_dir():
                continue
            try:
                date.fromisoformat(sub.name)
            except ValueError:
                continue
            if (sub / f"{symbol.strip().upper()}.parquet").exists():
                out.append(sub.name)
        return sorted(out, reverse=True)
    except Exception:  # noqa: BLE001
        return []


def parse_eastmoney_hk_kline(rows: list, date_str: str, span_min: int) -> dict:
    """东财港股 K 线 → day 结构。volume 股→手, amount 已是元。"""
    unified: list[dict] = []
    for row in rows:
        try:
            parts = str(row).split(",")
            dt = datetime.strptime(parts[0].strip(), "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
            o, c, h, low = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
            v_shares = float(parts[5])
            amt = float(parts[6])
            unified.append({
                "dt": dt, "o": o, "c": c, "h": h, "l": low,
                "v": v_shares / 100.0, "amt": amt, "source": "eastmoney",
            })
        except (ValueError, TypeError, IndexError):
            continue
    return _parse_day_from_bars(unified, date_str, span_min)


def _eastmoney_last_close_before(rows: list, date_str: str) -> float | None:
    by_day: dict[str, float] = {}
    for row in rows:
        try:
            parts = str(row).split(",")
            d = parts[0].strip()[:10]
            if len(d) != 10 or d >= date_str:
                continue
            by_day[d] = float(parts[2])
        except (ValueError, TypeError, IndexError):
            continue
    if not by_day:
        return None
    return by_day[max(by_day)]


def parse_tencent_hk_minute(payload: dict, date_str: str,
                            span_min: int) -> dict:
    """腾讯港股当日分钟分时 → day 结构 (用累计量/额差分近似分钟 bar)。"""
    if not payload or payload.get("date") != date_str:
        return {"date": date_str, "pre_close": None, "bars": [], "source": ""}
    unified: list[dict] = []
    prev_price: float | None = None
    prev_v = 0.0
    prev_amt = 0.0
    for row in payload.get("rows") or []:
        try:
            parts = str(row).split()
            hhmm = parts[0]
            if len(hhmm) != 4:
                continue
            dt = datetime.strptime(f"{date_str} {hhmm}", "%Y-%m-%d %H%M").replace(tzinfo=CN_TZ)
            p = float(parts[1])
            cum_v = float(parts[2])   # 股
            cum_amt = float(parts[3])  # 元
        except (ValueError, TypeError, IndexError):
            continue
        dv = max(0.0, cum_v - prev_v)
        damt = max(0.0, cum_amt - prev_amt)
        o = prev_price if prev_price is not None else p
        unified.append({
            "dt": dt, "o": o, "c": p, "h": max(o, p), "l": min(o, p),
            "v": dv / 100.0, "amt": damt, "source": "tencent_minute",
        })
        prev_price = p
        prev_v, prev_amt = cum_v, cum_amt
    day = _parse_day_from_bars(unified, date_str, span_min)
    if day["bars"]:
        qt = payload.get("qt") or []
        if len(qt) > 4:
            try:
                prev_close = float(qt[4])
            except (ValueError, TypeError):
                prev_close = None
            if prev_close is not None and prev_close > 0:
                day["pre_close"] = prev_close
    return day


def parse_tencent_hk_day(item: dict | None, date_str: str,
                         span_min: int) -> dict:
    """腾讯港股 day/query 单日分钟项 → day 结构 (prec 为昨收)。"""
    if not item or not item.get("rows"):
        return {"date": date_str, "pre_close": None, "bars": [], "source": ""}
    day = parse_tencent_hk_minute(
        {"date": date_str, "rows": item.get("rows"), "qt": []},
        date_str, span_min,
    )
    if day["bars"]:
        day["source"] = "tencent_day"
        try:
            prev_close = float(item.get("prec"))
        except (ValueError, TypeError):
            prev_close = None
        if prev_close is not None and prev_close > 0:
            day["pre_close"] = prev_close
    return day


def parse_sina_kline(rows: list[dict], date_str: str, span_min: int) -> dict:
    """新浪 getKLineData → day 结构。

    row: {day, open, high, low, close, volume(股), amount(元)}; volume 股→手。
    """
    unified: list[dict] = []
    for r in rows:
        try:
            dt = datetime.strptime(str(r["day"]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
            unified.append({
                "dt": dt,
                "o": float(r["open"]), "c": float(r["close"]),
                "h": float(r["high"]), "l": float(r["low"]),
                "v": float(r["volume"]) / 100.0, "amt": float(r["amount"]),
                "source": "sina",
            })
        except (ValueError, TypeError, KeyError):
            continue
    return _parse_day_from_bars(unified, date_str, span_min)


# ── 对外接口 ────────────────────────────────────────────────


def _dates_meta_path(symbol: str) -> Path:
    return _cache_dir() / f"_dates_{symbol}.json"


def _cached_bar_dates(symbol: str) -> list[str]:
    """扫描本地 replay_cache，返回该标的已缓存分钟线的交易日 (降序)。"""
    prefix = f"{symbol}_"
    dates: set[str] = set()
    try:
        for path in _cache_dir().iterdir():
            if not path.is_file() or not path.name.endswith(".json"):
                continue
            if path.name.startswith("_dates_") or not path.name.startswith(prefix):
                continue
            date_str = path.name[len(prefix):-5]
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                continue
            dates.add(date_str)
    except OSError:
        return []
    return sorted(dates, reverse=True)


def _read_dates_meta(symbol: str) -> tuple[float, list[str]] | None:
    try:
        raw = json.loads(_dates_meta_path(symbol).read_text(encoding="utf-8"))
        dates = [str(d) for d in raw.get("dates") or []]
        return float(raw.get("updated_at") or 0.0), dates
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _write_dates_meta(symbol: str, dates: list[str], now_ts: float) -> None:
    try:
        _dates_meta_path(symbol).write_text(
            json.dumps({"updated_at": now_ts, "dates": dates}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as e:
        logger.debug("replay dates cache write failed: %s", e)


def _merge_dates(*groups: list[str]) -> list[str]:
    merged: set[str] = set()
    for dates in groups:
        merged.update(dates)
    return sorted(merged, reverse=True)


def list_replay_dates(symbol: str) -> list[str]:
    """该标的最近可回放的交易日列表 (降序, 约 50 个交易日; 腾讯 m15 窗口)。

    优先使用内存/磁盘日期缓存与本地已缓存分钟线日期；仅在日期列表缓存
    过期或缺失时才访问外部源，外部源失败时回退到本地已有日期。
    """
    now_ts = datetime.now().timestamp()
    cached = _dates_cache.get(symbol)
    if cached and now_ts < cached[0]:
        return list(cached[1])
    local_dates = _cached_bar_dates(symbol)
    hk = _is_hk_symbol(symbol)
    us = _is_us_symbol(symbol)
    # 美股: 本地 free_realtime 落盘分区（含夜盘全时段）优先纳入可回放日期
    local_rt_dates = _local_realtime_dates(symbol) if us else []
    meta = _read_dates_meta(symbol)
    if meta is not None and now_ts - meta[0] < _DATES_META_TTL:
        dates = _merge_dates(meta[1], local_dates, local_rt_dates)
        if dates:
            _dates_cache[symbol] = (now_ts + _DATES_CACHE_TTL, dates)
            return dates
    raw: list = []
    fetch_error: Exception | None = None
    try:
        if us:
            raw = _eastmoney_us_kline(symbol, 15, 1000)
        else:
            raw = _eastmoney_hk_kline(symbol, 15, 1000) if hk else _tencent_mkline(symbol, "m15", 800)
    except Exception as e:
        fetch_error = e
        logger.warning("replay dates fetch failed for %s: %s", symbol, e)
    network_dates: list[str] = []
    if us:
        for row in raw:
            try:
                dt_cn = datetime.strptime(str(row).split(",", 1)[0].strip(), "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                d = (dt_cn.astimezone(US_TZ) - timedelta(hours=4)).date().isoformat()
            except (ValueError, TypeError):
                continue
            if d not in network_dates:
                network_dates.append(d)
    elif hk:
        if not raw:
            try:
                minute_payload = _tencent_hk_minute(symbol)
            except Exception as e:
                logger.warning("replay hk minute dates fallback failed for %s: %s", symbol, e)
                minute_payload = None
            if minute_payload and minute_payload.get("date"):
                network_dates.append(str(minute_payload["date"]))
            try:
                hk_days = _tencent_hk_days(symbol)
            except Exception as e:
                logger.warning("replay hk day dates fallback failed for %s: %s", symbol, e)
                hk_days = {}
            for d in hk_days:
                if d not in network_dates:
                    network_dates.append(d)
        for row in raw:
            d = str(row).split(",", 1)[0].strip()[:10]
            if len(d) == 10 and d not in network_dates:
                network_dates.append(d)
    else:
        for b in raw:
            d = str(b[0])[:8]
            if len(d) == 8:
                d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
                if d not in network_dates:
                    network_dates.append(d)
    if fetch_error is not None and not network_dates:
        fallback = _merge_dates(meta[1] if meta else [], local_dates, local_rt_dates)
        if fallback:
            _dates_cache[symbol] = (now_ts + _DATES_CACHE_TTL, fallback)
        return fallback
    network_dates.sort(reverse=True)
    dates = _merge_dates(network_dates, local_dates, local_rt_dates)
    _dates_cache[symbol] = (now_ts + _DATES_CACHE_TTL, dates)
    if dates:
        _write_dates_meta(symbol, dates, now_ts)
    return dates


def _day_from_source(symbol: str, date_str: str, source: str,
                     span_min: int, datalen: int) -> dict | None:
    """从指定源拉原始数据并解析出目标日; 该日无数据返回 None。"""
    day: dict | None = None
    try:
        if source == "free_realtime":
            day = _local_realtime_day(symbol, date_str)
        elif source == "eastmoney_us":
            day = parse_eastmoney_us_kline(
                _eastmoney_us_kline(symbol, span_min, datalen), date_str, span_min
            )
        elif source == "eastmoney":
            day = parse_eastmoney_hk_kline(
                _eastmoney_hk_kline(symbol, span_min, datalen), date_str, span_min
            )
        elif source == "tencent_hk_minute":
            payload = _tencent_hk_minute(symbol)
            day = parse_tencent_hk_minute(payload, date_str, span_min) if payload else None
        elif source == "tencent_hk_day":
            items = _tencent_hk_days(symbol)
            item = items.get(date_str)
            day = parse_tencent_hk_day(item, date_str, span_min) if item else None
        elif source == "tencent":
            day = parse_tencent_mkline(
                _tencent_mkline(symbol, f"m{span_min}", datalen), date_str, span_min
            )
        else:
            day = parse_sina_kline(
                _sina_kline(symbol, span_min, datalen), date_str, span_min
            )
    except Exception as e:
        logger.warning("replay fetch failed for %s %s (%s): %s",
                       symbol, date_str, source, e)
        return None
    return day if day["bars"] else None


def fetch_minute_bars(symbol: str, date_str: str, use_cache: bool = True) -> dict | None:
    """拉取/读取某标的某交易日的真实分钟 bar (粒度自动: 1分 → 5分 → 15分)。"""
    cache_path = _cache_dir() / f"{symbol}_{date_str}.json"
    if use_cache:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            stale_us = _is_us_symbol(symbol) and "tencent_us_minute" not in str(
                cached.get("source") or ""
            )
            if (
                not stale_us
                and cached.get("date") == date_str
                and cached.get("bars")
            ):
                return cached
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    # 来源链: A 股 腾讯1分 → 新浪5分 → 腾讯15分;
    # 港股 东财1分 → 5分 → 15分 → 腾讯当日分钟分时 → 腾讯5日分钟分时 (历史日兜底)
    if _is_us_symbol(symbol):
        # 本地 free_realtime 真实落盘 (全时段) + 腾讯美股分钟分时 (09:30 起) 按分钟合并;
        # 两者都无数据时回退东财分钟线 (仅常规时段)
        day = _us_tencent_merged_day(symbol, date_str)
        if day is None:
            for source, span_min, datalen in (
                ("eastmoney_us", 1, 1000),
                ("eastmoney_us", 5, 1000),
                ("eastmoney_us", 15, 1000),
            ):
                day = _day_from_source(symbol, date_str, source, span_min, datalen)
                if day is not None:
                    break
    else:
        if _is_hk_symbol(symbol):
            sources = (
                ("eastmoney", 1, 1000),
                ("eastmoney", 5, 1000),
                ("eastmoney", 15, 1000),
                ("tencent_hk_minute", 1, 1000),
                ("tencent_hk_day", 1, 1000),
            )
        else:
            sources = (("tencent", 1, 800), ("sina", 5, 1000), ("tencent", 15, 800))
        day = None
        for source, span_min, datalen in sources:
            day = _day_from_source(symbol, date_str, source, span_min, datalen)
            if day is not None:
                break
    if day is None:
        logger.warning("replay: %s %s 所有来源均无分钟K线数据", symbol, date_str)
        return None
    if _is_us_symbol(symbol) and day.get("pre_close") is None:
        try:
            wider = parse_eastmoney_us_kline(
                _eastmoney_us_kline(symbol, 5, 1000), date_str, 5
            )
            if wider.get("pre_close"):
                day["pre_close"] = wider["pre_close"]
        except Exception as e:
            logger.debug("replay us prev_close fetch failed for %s: %s", symbol, e)
    # 港股 klt=1 只返回当日根数, 缺昨日收盘时用 5/15 分钟窗口补齐昨收
    if _is_hk_symbol(symbol) and day.get("pre_close") is None:
        for span_min in (5, 15):
            try:
                prev = _eastmoney_last_close_before(
                    _eastmoney_hk_kline(symbol, span_min, 1000), date_str
                )
            except Exception as e:
                logger.warning("replay hk prev_close fetch failed for %s (%s): %s",
                               symbol, span_min, e)
                continue
            if prev is not None:
                day["pre_close"] = prev
                break
        if day.get("pre_close") is None:
            try:
                payload = _tencent_hk_minute(symbol)
            except Exception as e:
                logger.warning("replay hk prev_close minute fallback failed for %s: %s",
                               symbol, e)
                payload = None
            if payload and payload.get("date") == date_str:
                qt = payload.get("qt") or []
                try:
                    prev = float(qt[4]) if len(qt) > 4 else None
                except (ValueError, TypeError):
                    prev = None
                if prev is not None and prev > 0:
                    day["pre_close"] = prev
    try:
        cache_path.write_text(json.dumps(day, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logger.debug("replay cache write failed: %s", e)
    return day
