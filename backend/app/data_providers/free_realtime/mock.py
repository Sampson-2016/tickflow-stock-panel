"""Mock 实时行情 provider。

用于测试页模拟行情数据。支持:
  - 配置标的开盘价/波动率
  - 平缓随机游走（单步变动 ≤ volatility_pct * price）
  - 概率性失败注入（fail_rate）
  - 连续失败注入（inject_fail）
  - 确定性 seed
  - 虚拟时钟（start_time）：从历史起点回放已发生 tick

PR1 提供基础骨架，完整测试页逻辑（加速倍率/交易时段绕过）在 PR4 完善。
"""
from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta
from datetime import time as dt_time

import polars as pl

from app.data_providers.free_realtime.base import FreeRealtimeProvider
from app.data_providers.free_realtime.schemas import (
    FREE_REALTIME_SCHEMA,
    empty_realtime_df,
    infer_asset_type,
)
from app.markets import CN_TZ, MARKET_HK, MARKET_US, US_TZ, market_of

logger = logging.getLogger(__name__)

# 兜底开盘价
_DEFAULT_BASE_PRICE = 10.0
# 价格围绕基准价的最大波动幅度（±10%），防止随机游走漂移到离谱价位
_PRICE_BAND_PCT = 0.10
# 「查无日线数据」负缓存 TTL（秒）：避免无日线标的每 tick 重复全量扫描
_NEG_CACHE_TTL_SEC = 300.0
# 日线收盘价缓存: symbol -> (date, last_close | None, expire_ts)
# close=None 为负缓存（该标的查无数据），到 expire_ts 前直接返回 None
_close_cache: dict[str, tuple] = {}

# 虚拟时钟下各市场可生成行情的时段（含开市前 09:15 起点，与实时抓取时段一致）。
# 混合批次逐标的判断：A 股 15:00 收盘后港股继续到 16:00，A 股午休时港股 11:30-12:00 仍交易。
_MOCK_SESSIONS: dict[str, tuple[tuple[dt_time, dt_time], ...]] = {
    "cn": ((dt_time(9, 15), dt_time(11, 30)), (dt_time(13, 0), dt_time(15, 0))),
    MARKET_HK: ((dt_time(9, 15), dt_time(12, 0)), (dt_time(13, 0), dt_time(16, 0))),
    # 美股全时段回放（盘前/盘中/盘后/夜盘 24h，美东 04:00 日界）：
    # 具体起止由 _session_start_dt / _session_end_dt 的 US 分支按 ET 04:00 计算。
    MARKET_US: ((dt_time(0, 0), dt_time(23, 59)),),
}


def _market_sessions(symbol: str) -> tuple[tuple[dt_time, dt_time], ...]:
    return _MOCK_SESSIONS.get(market_of(str(symbol)), _MOCK_SESSIONS["cn"])


def _market_tz(symbol: str):
    return US_TZ if market_of(str(symbol)) == MARKET_US else CN_TZ


def _symbol_open_at(symbol: str, now: datetime) -> bool:
    """按标的市场本地时间判断是否处于交易时段（美股全时段，自动换算美东）。"""
    if market_of(str(symbol)) == MARKET_US:
        return True
    local_t = now.astimezone(_market_tz(symbol)).time()
    return any(start <= local_t < end for start, end in _market_sessions(symbol))


def _trade_date_of(symbol: str, now: datetime):
    """标的口径交易日：美股按美东 04:00 日界，其余按北京日期。"""
    from app.markets import trade_date_of_ms

    return trade_date_of_ms(int(now.timestamp() * 1000), str(symbol))


def _bar_minute_of(symbol: str, now: datetime) -> int:
    """分钟刻度：美股返回相对 ET 04:00 日界的分钟 (0..1439)，其余为钟面分钟。"""
    if market_of(str(symbol)) == MARKET_US:
        et = now.astimezone(US_TZ)
        return (et.hour * 60 + et.minute - 240) % 1440
    local = now.astimezone(_market_tz(symbol))
    return local.hour * 60 + local.minute


def _resolve_last_close(symbol: str) -> float | None:
    """取该标的日线数据中最后一个交易日的 raw_close（当日缓存 + 负缓存）。

    用于 mock 未配置 base_prices 时自动以真实最近收盘价为基准，
    避免 mock 价格（如 10 元）与真实股价（如 345 元）严重脱节。
    取不到时返回 None（调用方兜底 _DEFAULT_BASE_PRICE）；
    「确认查无数据」会缓存 _NEG_CACHE_TTL_SEC 秒，repo 未就绪等瞬态
    错误不缓存（下次重试）。
    """
    today = datetime.now(CN_TZ).date()
    now_ts = time.time()
    cached = _close_cache.get(symbol)
    if cached:
        cdate, close, expire_ts = cached
        if close is not None and cdate == today:
            return close
        if close is None and now_ts < expire_ts:
            return None
    fallback = cached[1] if cached and cached[1] is not None else None
    try:
        from app.main import app as _fastapp

        repo = getattr(_fastapp.state, "repo", None)
        if repo is None:
            return fallback
        end = today
        start = end - timedelta(days=30)
        df = repo.get_daily(symbol, start, end, columns=["date", "raw_close"])
        vals = [
            v for v in df.sort("date")["raw_close"].to_list()
            if v is not None and v > 0
        ] if "raw_close" in df.columns else []
        if not vals:
            # 美股日线通常不在本地 repo，用新浪实时报价的昨收/现价兜底一次
            if market_of(str(symbol)) == MARKET_US:
                try:
                    from app.data_providers.free_realtime.sina import SinaProvider

                    q = SinaProvider().get_realtime([symbol])
                    if not q.is_empty():
                        row = q.row(0, named=True)
                        quote = row.get("prev_close") or row.get("last_price")
                        if quote is not None and float(quote) > 0:
                            close = float(quote)
                            _close_cache[symbol] = (today, close, 0.0)
                            return close
                except Exception as e:
                    logger.debug("mock us quote fallback failed for %s: %s", symbol, e)
            # 确认查无数据：写负缓存，避免每 tick 重复扫描
            _close_cache[symbol] = (today, None, now_ts + _NEG_CACHE_TTL_SEC)
            return fallback
        close = float(vals[-1])
        _close_cache[symbol] = (today, close, 0.0)
        return close
    except Exception:
        # 瞬态错误（repo 未就绪等）不缓存，下次 tick 重试
        return fallback


def _parse_start_time(raw: str | None) -> dt_time | None:
    """解析 "HH:MM" 格式的虚拟时钟起点，失败返回 None。"""
    if not raw:
        return None
    try:
        h, m = str(raw).strip().split(":")
        return dt_time(int(h), int(m))
    except Exception:
        return None


class MockProvider(FreeRealtimeProvider):
    """Mock 实时报价 provider。

    config 格式:
        {
            "symbols": ["600000.SH"],            # 可选，仅文档作用
            "base_prices": {"600000.SH": 10.0},  # 开盘价/昨收
            "names": {"600000.SH": "浦发银行"},
            "volatility_pct": 0.01,              # 单步变动幅度 = price * vol
            "fail_rate": 0.0,                    # 0~1 概率性失败
            "seed": 42,                          # 确定性
            "interval_seconds": 1.0,             # 基础间隔（PR4 加速用）
            "acceleration": 1,                   # 1/3/10/30/60/120/300/600/1200
            "start_time": "09:15",              # 虚拟时钟起点（可选）
        }
    """

    def __init__(self, config: dict | None = None) -> None:
        self.name = "mock"
        self._config: dict = dict(config) if config else {}
        self._rng = random.Random(self._config.get("seed"))
        self._current_prices: dict[str, float] = {}
        # 日内高低价累计: symbol -> (trade_date, day_high, day_low)
        # high/low 不只相对 base 单点计算，分时图日高日低与实际曲线一致
        self._day_extremes: dict[str, tuple] = {}
        # 当日累计成交量/成交额: symbol -> (trade_date, cum_lots, cum_amount)
        # 与真实源口径一致 (volume=当日累计手, amount=当日累计成交额 Σprice×Δ量):
        #  - VWAP = amount/(volume*100) = 量加权均价 ≠ 现价 → 持仓T VWAP回归可触发
        #  - 前端均价线 (ΣΔamount/ΣΔvolume股) 为真实均价, 不再被拉飞
        #  - 分钟量差分单调可判别 (累计口径)
        self._cum_volume: dict[str, tuple] = {}
        # 真实分时回放模式 (mode="real"): (symbol, date) -> day 数据的内存缓存
        self._replay_days: dict[tuple[str, str], dict | None] = {}
        # 连续失败注入：剩余次数
        self._fail_remaining: int = 0
        # 虚拟时钟：若 start_time 配置则每次 get_realtime 推进一个 base interval
        self._mock_clock: datetime | None = None
        self._mock_end_dt: datetime | None = None
        self._init_mock_clock()

    def set_config(self, config: dict) -> None:
        """整体替换配置并重置状态。"""
        self._config = dict(config)
        self._rng = random.Random(self._config.get("seed"))
        self._current_prices.clear()
        self._day_extremes.clear()
        self._cum_volume.clear()
        self._replay_days.clear()
        self._fail_remaining = 0
        self._init_mock_clock()

    def clear_replay_memory(self) -> None:
        """仅清空内存回放引用; 磁盘 replay_cache 原始分钟线保留。"""
        self._replay_days.clear()

    def set_tick_interval(self, seconds: float) -> None:
        """仅更新 tick 间隔（虚拟时钟推进步长），不重置价格序列与 RNG。

        用于测试页 mock 循环跟随用户在「A股免费实时行情」配置面板修改的
        刷新间隔（interval_sec）——避免 set_config 重置 _current_prices
        导致价格序列断裂。
        """
        if seconds <= 0:
            return
        self._config["interval_seconds"] = float(seconds)

    def set_names(self, names: dict[str, str]) -> None:
        """补充标的展示名（不重置价格序列与 RNG）；已有有效名称不覆盖。"""
        cur = self._config.setdefault("names", {})
        for sym, name in (names or {}).items():
            s = str(sym).strip().upper()
            n = str(name or "").strip()
            if s and n and n != s and (not cur.get(s) or str(cur.get(s)) == s):
                cur[s] = n

    def _init_mock_clock(self) -> None:
        """根据 start_time 配置初始化虚拟时钟。

        随机模式: 今日 + start_time; 真实回放模式: replay_date + start_time
        (tick 时间戳落在被回放的交易日, 分时图/信号/分钟 bar 日期口径一致)。
        """
        t = _parse_start_time(self._config.get("start_time"))
        if t is None:
            self._mock_clock = None
        else:
            day = self._replay_day_date() or datetime.now(CN_TZ).date()
            self._mock_clock = datetime(
                day.year, day.month, day.day, t.hour, t.minute, tzinfo=CN_TZ
            )
        self._session_ended = False
        self._mock_end_dt = None

    def _replay_day_date(self):
        """真实回放模式的交易日 (date 对象); 非回放模式或日期非法返回 None。"""
        if str(self._config.get("mode") or "random") != "real":
            return None
        raw = str(self._config.get("replay_date") or "").strip()
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return None

    def _session_end_time(self, symbols: list[str] | None = None) -> dt_time:
        """虚拟交易日收盘时刻 (config end_time 优先; 默认取所含市场的最晚收盘时间)。

        纯港股 16:00, 纯 A 股 15:00; 混合标的取 16:00 作为整体结束时刻,
        各标的各自的收盘由 get_realtime 逐标的时段过滤控制 (A 股 15:00 后不再出行情)。
        """
        explicit = _parse_start_time(self._config.get("end_time"))
        if explicit is not None:
            return explicit
        if symbols:
            ends = [_market_sessions(str(s))[-1][1] for s in symbols if s]
            if ends:
                return max(ends)
        return dt_time(15, 0)

    def _session_end_dt(self, from_dt: datetime, symbols: list[str]) -> datetime:
        """绝对时间口径的 mock 结束时刻；美股盘会跨北京午夜，不能只比 HH:MM。"""
        if not symbols:
            return from_dt.replace(hour=15, minute=0, second=0, microsecond=0)
        explicit = _parse_start_time(self._config.get("end_time"))
        if explicit is not None:
            return from_dt.replace(
                hour=explicit.hour, minute=explicit.minute,
                second=0, microsecond=0,
            )
        if from_dt.tzinfo is None:
            from_dt = from_dt.replace(tzinfo=CN_TZ)
        per_symbol_ends: list[datetime] = []
        for sym in symbols:
            if market_of(str(sym)) == MARKET_US:
                # 美股全时段回放: 结束于下一个美东 04:00 日界（盘中/盘后/夜盘连播）
                from app.markets import us_trade_date

                aware = from_dt if from_dt.tzinfo is not None else from_dt.replace(tzinfo=CN_TZ)
                td = us_trade_date(aware)
                end_et = datetime.combine(td + timedelta(days=1), dt_time(4, 0), tzinfo=US_TZ)
                per_symbol_ends.append(end_et.astimezone(aware.tzinfo))
                continue
            tz = _market_tz(sym)
            local_date = from_dt.astimezone(tz).date()
            for delta in (0, 1, 2):
                day = local_date + timedelta(days=delta)
                ends = [
                    datetime.combine(day, end_t, tzinfo=tz)
                    for _, end_t in _market_sessions(str(sym))
                ]
                future = [e for e in ends if e > from_dt]
                if future:
                    # 当天还有下午盘/尾盘时以当天最后收盘为准（午休不是收盘）
                    per_symbol_ends.append(max(ends))
                    break
        return max(per_symbol_ends) if per_symbol_ends else from_dt.replace(
            hour=15, minute=0, second=0, microsecond=0
        )

    def _session_start_dt(self, at_dt: datetime, symbols: list[str]) -> datetime:
        """回填起点：各标的市场当段开盘时刻的最早值（美股自动换算）。"""
        if not symbols:
            return at_dt.replace(hour=9, minute=15, second=0, microsecond=0)
        starts: list[datetime] = []
        for sym in symbols:
            if market_of(str(sym)) == MARKET_US:
                # 美股全时段回放: 起点 = 所属交易日的 ET 04:00 日界
                from app.markets import us_trade_date

                aware = at_dt if at_dt.tzinfo is not None else at_dt.replace(tzinfo=CN_TZ)
                td = us_trade_date(aware)
                start_et = datetime.combine(td, dt_time(4, 0), tzinfo=US_TZ)
                starts.append(start_et.astimezone(aware.tzinfo))
                continue
            tz = _market_tz(sym)
            local_date = at_dt.astimezone(tz).date()
            day_starts = [
                datetime.combine(local_date, st, tzinfo=tz)
                for st, _ in _market_sessions(str(sym))
            ]
            passed = [s for s in day_starts if s <= at_dt]
            starts.append(max(passed) if passed else min(day_starts))
        return min(starts)

    def _with_replay_date(self, dt: datetime) -> datetime:
        day = self._replay_day_date()
        if day is None:
            return dt
        local = dt.astimezone(CN_TZ)
        return local.replace(year=day.year, month=day.month, day=day.day)

    def mock_session_start(self, symbols: list[str], at_dt: datetime) -> datetime:
        """供 mock 循环计算回填起点。

        注意：at_dt 已由 _mock_loop 按 replay_date（美股含跨日对齐）构造好日期，
        不能再做 _with_replay_date 替换，否则美股夜盘（北京 D+1 上午）会被拨回 D。
        """
        return self._session_start_dt(at_dt, symbols)

    def align_replay_start(self, mock_start: datetime, symbols: list[str]) -> datetime:
        """真实回放启动时，把美股起点对齐到回放交易日的时段锚点。

        start_time 是北京钟面时间，受夏令时影响（16:00/17:00 = 美东 04:00 盘前、
        08:00/09:00 = 美东 20:00 夜盘等）。这里以 replay_date 作为交易日在美东
        构造 04:00 / 09:30 / 20:00 三个锚点，取北京钟面最接近 start_time 的那个，
        保证虚拟时钟从该交易日的某个时段起点开始（夜盘锚点自然落在北京次日早晨）。
        仅当批次全为美股生效；混合批次保持原样，避免挪动 A股/港股日期。
        """
        day = self._replay_day_date()
        if day is None or not symbols:
            return mock_start
        if not all(market_of(str(s)) == MARKET_US for s in symbols):
            return mock_start
        aware = mock_start if mock_start.tzinfo is not None else mock_start.replace(tzinfo=CN_TZ)
        bj = aware.astimezone(CN_TZ)
        bj_min = bj.hour * 60 + bj.minute
        candidates = [
            datetime.combine(day, dt_time(h, m), tzinfo=US_TZ).astimezone(CN_TZ)
            for h, m in ((4, 0), (9, 30), (20, 0))
        ]

        def _clock_diff(a: int, b: int) -> int:
            d = abs(a - b) % 1440
            return min(d, 1440 - d)

        return min(candidates, key=lambda c: _clock_diff(c.hour * 60 + c.minute, bj_min))

    def _skip_lunch(self, symbols: list[str]) -> None:
        """时钟落在所有请求标的均休市的午休窗口时跳到 13:00。

        A 股午休 11:30-13:00, 港股 12:00-13:00; 混合批次 11:30-12:00 港股仍交易,
        不跳过 (只为仍开市的港股生成行情), 12:00 后所有市场均休市再跳到 13:00。
        """
        if self._mock_clock is None or not symbols:
            return
        t = self._mock_clock.astimezone(CN_TZ).time()
        if dt_time(11, 30) <= t < dt_time(13, 0) and not any(
            _symbol_open_at(str(s), self._mock_clock) for s in symbols
        ):
            self._mock_clock = self._mock_clock.replace(
                hour=13, minute=0, second=0, microsecond=0
            )

    def mock_clock(self) -> datetime | None:
        """当前虚拟时钟；None 表示使用真实时间。"""
        return self._mock_clock

    def set_mock_clock(self, dt: datetime, keep_date: bool = False) -> None:
        """外部强制设置虚拟时钟（用于回放控制）。

        真实回放模式下仅保留时刻部分, 日期统一重置到 replay_date ——
        _mock_loop 用「今日」计算起点, 不重置会让 tick 日期与回放交易日脱节。
        keep_date=True 时保留 dt 自带日期（美股 24h 回放夜盘会跨到回放日次日，
        主循环内部保存/恢复时钟时必须保留真实日期，不能重置回 replay_date）。
        """
        day = None if keep_date else self._replay_day_date()
        if day is not None:
            dt = dt.replace(year=day.year, month=day.month, day=day.day)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        self._mock_clock = dt
        self._session_ended = False
        self._mock_end_dt = None

    def step_mock_clock(self, delta_seconds: float) -> None:
        """推进虚拟时钟；仅当 start_time 已配置时生效。"""
        if self._mock_clock is not None:
            self._mock_clock = self._mock_clock + timedelta(seconds=delta_seconds)

    def backfill(self, symbols: list[str], from_dt: datetime, to_dt: datetime,
                 interval_sec: float) -> pl.DataFrame:
        """快速回放 [from_dt, to_dt) 段所有 tick，按 interval_sec 间隔，单次返回。

        用于 mock 启动时一次性补齐 9:15 → start_time 段的历史数据，
        之后 _mock_loop 进入 1-tick-per-interval 的流式生成（"两个接口"中的另一个）。

        约定（与 _mock_loop 流式路径保持一致，保证时间轴连续无重叠）:
          - 第一个 tick 时间戳 = from_dt（如 09:15:00）
          - 最后一个 tick 时间戳 = to_dt - interval_sec（如 09:59:54，interval=6s, to=10:00）
          - 返回时 mock_clock 停在最后一个 tick 的时间戳，留给 _mock_loop 流式循环接管：
            下一次 get_realtime 推进到 to_dt，生成 tick 在 to_dt（如 10:00:00），无缝衔接

        返回单 DataFrame，包含所有 symbols 在所有时间点的 tick（已合并）。
        """
        if not symbols or interval_sec <= 0 or to_dt <= from_dt:
            return empty_realtime_df()

        # 真实回放模式: _mock_loop 传入的 from/to 是「今日」时间戳,
        # 统一重置到 replay_date, 保证回放段与流式段日期口径一致
        day = self._replay_day_date()
        if day is not None:
            from_dt = from_dt.replace(year=day.year, month=day.month, day=day.day)
            to_dt = to_dt.replace(year=day.year, month=day.month, day=day.day)

        # 钳制到虚拟交易日收盘: 越过 end_time 后 get_realtime 会置收盘标志并
        # 停止推进时钟, 回放 while 循环依赖时钟推进, 不钳会死循环
        end_dt = self._session_end_dt(from_dt, symbols)
        prev_end = self._mock_end_dt
        self._mock_end_dt = end_dt
        if end_dt > from_dt and to_dt > end_dt:
            to_dt = end_dt

        # 让第一个 tick 落在 from_dt：get_realtime 内部先 advance +interval 再生成 tick
        # 所以 clock 设为 from_dt - interval，第一次调用后 advance 到 from_dt
        self._mock_clock = from_dt - timedelta(seconds=interval_sec)
        self._config["interval_seconds"] = float(interval_sec)

        rows: list[pl.DataFrame] = []
        try:
            # 循环：检查"下一次推进后是否会越界"，避免生成多余的 tick（也避免浪费 RNG step）
            while self._mock_clock is not None and \
                    self._mock_clock + timedelta(seconds=interval_sec) < to_dt:
                df = self.get_realtime(symbols)
                if not df.is_empty():
                    rows.append(df)
        finally:
            # backfill 只借用临时收盘界; 恢复主回放循环原有状态
            self._mock_end_dt = prev_end

        if not rows:
            return empty_realtime_df()
        return pl.concat(rows)

    def inject_fail(self, consecutive: int = 1) -> None:
        """注入连续失败次数。接下来 consecutive 次返回空 DataFrame。"""
        self._fail_remaining = max(0, consecutive)

    def _next_price(self, symbol: str, base: float) -> float:
        """随机游走：单步变动 = uniform(-vol*prev, vol*prev)，并钳制在基准价 ±10%。"""
        prev = self._current_prices.get(symbol)
        lo = base * (1.0 - _PRICE_BAND_PCT)
        hi = base * (1.0 + _PRICE_BAND_PCT)
        if prev is None:
            price = base
        else:
            vol = self._config.get("volatility_pct", 0.01)
            delta = self._rng.uniform(-vol * prev, vol * prev)
            price = prev + delta
        price = min(hi, max(lo, price))
        if price <= 0:
            price = base
        self._current_prices[symbol] = price
        return price

    def get_realtime(self, symbols: list[str]) -> pl.DataFrame:
        if not symbols:
            return empty_realtime_df()
        # 连续失败注入优先
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            return empty_realtime_df()
        # 概率性失败
        fail_rate = self._config.get("fail_rate", 0.0)
        if fail_rate > 0 and self._rng.random() < fail_rate:
            return empty_realtime_df()

        # 虚拟时钟优先：每次调用前推进一个 base interval（仅回放/循环节奏一致）
        now = datetime.now(CN_TZ)
        if self._mock_clock is not None:
            if self._session_ended:
                # 虚拟交易日已收盘: 不再产生新数据 (行情源收盘语义),
                # 持仓T/超买超卖/分钟bar 下游自然全部停止, 时间轴停在 end_time
                return empty_realtime_df()
            base = float(self._config.get("interval_seconds", 1.0))
            if self._mock_clock.tzinfo is None:
                self._mock_clock = self._mock_clock.replace(tzinfo=CN_TZ)
            prev_clock = self._mock_clock
            if self._mock_end_dt is None:
                # 以本段起点定收盘（避免首次 tick 恰好跨过 15:00 时误算到次日）
                self._mock_end_dt = self._session_end_dt(prev_clock, symbols)
            self._mock_clock = self._mock_clock + timedelta(seconds=base)
            self._skip_lunch(symbols)
            now = self._mock_clock
            if now >= self._mock_end_dt:
                self._session_ended = True
                return empty_realtime_df()
            # 逐标的按所属市场本地时段过滤: 混合批次里已收盘/午休的标的不再生成行情
            active = [s for s in symbols if _symbol_open_at(str(s), now)]
            if not active:
                return empty_realtime_df()
            symbols = active
        ts_ms = int(now.timestamp() * 1000)
        trade_date = now.astimezone(CN_TZ).date()
        # 真实分时回放: 用最近 30 日真实 1 分钟 K 线重放该交易日;
        # 标的数据拉不到时逐标的回退随机游走
        if str(self._config.get("mode") or "random") == "real":
            return self._replay_frame(symbols, now, ts_ms, trade_date)
        return self._random_frame(symbols, now, ts_ms, trade_date)

    # ── 真实分时回放 (mode="real") ────────────────────────────

    def _load_replay_day(self, symbol: str) -> dict | None:
        """按 (symbol, replay_date) 取真实分钟 bar; 内存缓存 → 磁盘 → 网络。

        拉取失败缓存 None (本回合回退随机游走), 下次 set_config 或重启重试。
        replay_date 为空时自动取最近可回放交易日。
        """
        date_str = str(self._config.get("replay_date") or "").strip()
        if not date_str:
            try:
                from app.data_providers.free_realtime.replay import list_replay_dates

                dates = list_replay_dates(symbol)
                if not dates:
                    return None
                date_str = dates[0]
                self._config["replay_date"] = date_str
            except Exception:
                return None
        key = (symbol, date_str)
        if key in self._replay_days:
            return self._replay_days[key]
        try:
            from app.data_providers.free_realtime.replay import fetch_minute_bars

            day = fetch_minute_bars(symbol, date_str)
        except Exception:
            day = None
        self._replay_days[key] = day
        return day

    def _replay_frame(self, symbols: list[str], now: datetime, ts_ms: int,
                      trade_date) -> pl.DataFrame:
        """用真实分钟 bar 构造本轮行情; 无数据的标的回退随机游走。"""
        date_str = trade_date.strftime("%Y-%m-%d")
        rows: list[dict] = []
        base_prices = self._config.get("base_prices", {})
        names = self._config.get("names", {})
        for sym in symbols:
            day = self._load_replay_day(sym)
            if day is None:
                logger.warning("replay: %s 无真实数据, 该标的回退随机游走", sym)
                rows.extend(
                    self._random_frame([sym], now, ts_ms, trade_date).to_dicts()
                )
                continue
            rows.append(
                self._replay_row(sym, day, now, ts_ms, trade_date, date_str,
                                 base_prices, names)
            )
        return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)

    def _replay_row(self, sym: str, day: dict, now: datetime, ts_ms: int,
                    trade_date, date_str: str, base_prices: dict,
                    names: dict) -> dict:
        """把虚拟时钟映射到分钟 bar: 分钟内 o→c 线性插值, 量额按分钟累计。"""
        bars = day["bars"]
        now_m = _bar_minute_of(sym, now)
        idx = -1
        for i, b in enumerate(bars):
            # 东财 1 分钟 bar 时间戳 = 结束时刻 (m=571 即 09:30→09:31 那根),
            # 该 bar 覆盖 [m-1, m) 分钟窗口, 据此选当前 bar
            if b["m"] - 1 <= now_m:
                idx = i
            else:
                break
        cum_v = 0.0
        cum_amt = 0.0
        if idx >= 0:
            # 累计量/额只计已走完的分钟 bar (m <= 当前分钟):
            # 未走完的 bar 只有总量, 无法拆分到秒级
            done = idx
            if bars[idx]["m"] > now_m:
                done = idx - 1
            if done >= 0:
                cum_v = sum(b["v"] for b in bars[:done + 1])
                cum_amt = sum(b["amt"] for b in bars[:done + 1])
        if idx < 0:
            # 开盘前 (如 09:15-09:30): 定格首根 bar 开盘价, 量额为 0
            first = bars[0]
            price = first["o"]
            day_high = day_low = first["o"]
        else:
            cur = bars[idx]
            # bar 内线性插值 o→c (5/15 分钟 bar 同理): 覆盖窗口内按时间比例推进,
            # 曲线平滑接近真实盘口走势
            span = max(1, int(cur.get("span") or 1))
            f = min(1.0, max(0.0,
                ((now_m + now.second / 60.0) - (cur["m"] - span)) / span))
            price = cur["o"] + (cur["c"] - cur["o"]) * f
            day_high = max(b["h"] for b in bars[:idx + 1])
            day_low = min(b["l"] for b in bars[:idx + 1])
        prev_close = (
            day.get("pre_close")
            or base_prices.get(sym)
            or bars[0]["o"]
        )
        change_pct = (price - prev_close) / prev_close if prev_close else 0.0
        return {
            "symbol": sym,
            "name": names.get(sym, sym),
            "asset_type": infer_asset_type(sym),
            "last_price": round(price, 4),
            "open": bars[0]["o"],
            "prev_close": prev_close,
            "high": day_high,
            "low": day_low,
            "change_pct": change_pct,
            # 累计口径与真实快照一致: VWAP = amount/(volume*100) 为量加权均价
            "volume": float(cum_v),
            "amount": float(cum_amt),
            "bid1_price": round(price - 0.01, 4),
            "ask1_price": round(price + 0.01, 4),
            # 真实分钟 bar 无盘口: 盘口失衡策略在回放模式下不触发 (预期行为)
            "bid1_volume": 100.0,
            "ask1_volume": 100.0,
            "source": self.name,
            "ts_ms": ts_ms,
            "trade_date": _trade_date_of(sym, now),
        }

    def _random_frame(self, symbols: list[str], now: datetime, ts_ms: int,
                      trade_date) -> pl.DataFrame:
        """原随机游走行构造 (get_realtime 主体), replay 回退时复用。"""
        base_prices = self._config.get("base_prices", {})
        names = self._config.get("names", {})
        rows: list[dict] = []
        for sym in symbols:
            sym_trade_date = _trade_date_of(sym, now)
            base = base_prices.get(sym)
            if base is None or base <= 0:
                base = _resolve_last_close(sym) or _DEFAULT_BASE_PRICE
            price = self._next_price(sym, base)
            ext = self._day_extremes.get(sym)
            if ext is None or ext[0] != sym_trade_date:
                day_high, day_low = max(price, base), min(price, base)
            else:
                day_high, day_low = max(price, ext[1]), min(price, ext[2])
            self._day_extremes[sym] = (sym_trade_date, day_high, day_low)
            prev_close = base
            change_pct = (price - prev_close) / prev_close if prev_close else 0.0
            vol_step = float(self._rng.randint(100, 1000))
            cum = self._cum_volume.get(sym)
            if cum is None or cum[0] != sym_trade_date:
                total_vol, total_amt = vol_step, price * vol_step * 100.0
            else:
                total_vol = cum[1] + vol_step
                total_amt = cum[2] + price * vol_step * 100.0
            self._cum_volume[sym] = (sym_trade_date, total_vol, total_amt)
            rows.append({
                "symbol": sym,
                "name": names.get(sym, sym),
                "asset_type": infer_asset_type(sym),
                "last_price": price,
                "open": base,
                "prev_close": prev_close,
                "high": day_high,
                "low": day_low,
                "change_pct": change_pct,
                "volume": float(total_vol),
                "amount": float(total_amt),
                "bid1_price": round(price - 0.01, 4),
                "ask1_price": round(price + 0.01, 4),
                "bid1_volume": float(self._rng.randint(100, 1000)),
                "ask1_volume": float(self._rng.randint(100, 1000)),
                "source": self.name,
                "ts_ms": ts_ms,
                "trade_date": sym_trade_date,
            })
        return pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA)
