"""免费实时行情调度器 — 多源交替轮询 + 随机起点 + 连续失败熔断。

设计要点 (遵循 CONTRIBUTING.md §6.2 并发与 §5.2 监控要求):
  - 后台线程按用户配置的 interval 轮询；多源勾选时交替使用，每轮选一个源
  - 起始 sleep 随机（避免整数秒对齐外部接口）
  - 单源连续失败 N 次熔断，自动从轮询池摘除，复用 review_push_channels 推送告警
  - 拉取符号仅来自持仓T / 超买超卖 / 自选股 三个模块中已开启的标的（去重）
  - 失败 fail-closed：单源整批失败仅记录，不影响其他源；整批成功才落盘
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import datetime
from datetime import time as dt_time
from typing import ClassVar

from app.config import settings
from app.data_providers.free_realtime.registry import get_provider
from app.data_providers.free_realtime.schemas import empty_realtime_df
from app.markets import CN_TZ, MARKET_CN, MARKET_HK, MARKET_US, US_TZ, market_of
from app.services.free_realtime import config as fr_config
from app.services.free_realtime.store import RealtimeStore

logger = logging.getLogger(__name__)

# 单标的最多 50 只（避免外部接口被批量拉死）
_MAX_BATCH_SYMBOLS = 50

# A 股行情抓取时段（北京时间）
# - 9:15-9:30 早盘集合竞价（虚拟参考价会变化，需抓）
# - 9:30-11:30 上午连续竞价
# - 13:00-15:00 下午连续竞价 + 14:57-15:00 收盘集合竞价
# 3 点后竞价价格不再变化，停止抓取节省配额。
_CAPTURE_SESSIONS = (
    (dt_time(9, 15), dt_time(11, 30)),
    (dt_time(13, 0), dt_time(15, 0)),
)
# 港股：开市前时段 9:15-9:30 + 连续交易 9:30-12:00 / 13:00-16:00。
# A 股 15:00 收盘后港股仍在交易，不能再用 A 股时段一刀切跳过。
_HK_CAPTURE_SESSIONS = (
    (dt_time(9, 15), dt_time(12, 0)),
    (dt_time(13, 0), dt_time(16, 0)),
)

# 集合竞价时段：虚拟参考价/撮合价会跳变，不适合边沿触发信号评估。
# - 9:15-9:30 早盘集合竞价（9:25 撮合价、9:30 开盘价多次跳变）
# - 14:57-15:00 收盘集合竞价
_AUCTION_SESSIONS = (
    (dt_time(9, 15), dt_time(9, 30)),
    (dt_time(14, 57), dt_time(15, 0)),
)
# 港股开市前时段 9:15-9:30（撮合价跳变，同样静默; 14:57-15:00 港股仍连续交易）
_HK_AUCTION_SESSIONS = ((dt_time(9, 15), dt_time(9, 30)),)


def is_auction_now(dt: datetime | None = None) -> bool:
    """当前是否处于 A 股集合竞价时段（9:15-9:30 / 14:57-15:00，仅交易日）。

    集合竞价期间参考价不稳定，超买超卖等边沿触发模块应静默评估，
    避免噪声进出造成连环推送。
    """
    now = dt or datetime.now(CN_TZ)
    if now.weekday() >= 5:  # 5=Sat, 6=Sun
        return False
    t = now.time()
    return any(start <= t < end for start, end in _AUCTION_SESSIONS)


def is_symbol_auction_now(symbol: str, dt: datetime | None = None) -> bool:
    """该标的所属市场当前是否处于竞价/开市前静默时段（仅交易日）。

    混合批次不能用 A 股集合竞价统一静默：A 股 14:57-15:00 收盘集合竞价时
    港股仍在连续交易，港股 9:15-9:30 开市前阶段也应静默。
    """
    now = dt or datetime.now(CN_TZ)
    if now.weekday() >= 5:
        return False
    market = market_of(str(symbol))
    t = now.time()
    if market == MARKET_CN:
        return _in_sessions(t, _AUCTION_SESSIONS)
    if market == MARKET_HK:
        return _in_sessions(t, _HK_AUCTION_SESSIONS)
    return False


def _in_sessions(t: dt_time, sessions: tuple[tuple[dt_time, dt_time], ...]) -> bool:
    return any(start <= t < end for start, end in sessions)


def _to_cn_tz(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=CN_TZ)
    return now.astimezone(CN_TZ)


def _is_us_capture_now(now: datetime) -> bool:
    """美股 24x5 抓取时段（美东时间，含盘前/盘中/盘后/夜盘）。

    与 app.markets.is_us_market_open 同一口径（周日 20:00 开市 → 周五 20:00 收市），
    避免「评估闸门」与「抓取时段」各写一份规则产生分叉。
    """
    from app.markets import is_us_market_open

    return is_us_market_open(now)


def is_symbol_capture_now(symbol: str, dt: datetime | None = None) -> bool:
    """单个标的当前是否在其所属市场的抓取时段内。

    混合批次不能按「任一市场开市」整批放行：美股开市（北京时间夜间）时
    A股/港股已收盘，轮询到的只是上一交易日收盘快照，落盘会带错 trade_date、
    并把过期累计成交量/额混进分时聚合。按 symbol 逐票判断再截取 batch。
    """
    now = dt or datetime.now(CN_TZ)
    market = market_of(str(symbol))
    if market == MARKET_US:
        return _is_us_capture_now(now)
    cn_now = _to_cn_tz(now)
    if cn_now.weekday() >= 5:
        return False
    t = cn_now.time()
    if market == MARKET_HK:
        return _in_sessions(t, _HK_CAPTURE_SESSIONS)
    if market == MARKET_CN:
        return _in_sessions(t, _CAPTURE_SESSIONS)
    return False


def is_capture_now(dt: datetime | None = None, symbols: list[str] | None = None) -> bool:
    """当前是否处于免费行情抓取时段。

    - 不传 symbols：保持旧口径 A 股 9:15-11:30 + 13:00-15:00（兼容既有调用/测试）
    - 传 symbols：按标的所属市场判断，任一市场在交易即抓取。
      港股 9:15-12:00 / 13:00-16:00；美股按美东 24x5
      （盘前/盘中/盘后/夜盘，自动处理夏令时）。
    """
    now = dt or datetime.now(CN_TZ)
    cn_now = _to_cn_tz(now)
    if not symbols:
        if cn_now.weekday() >= 5:  # 5=Sat, 6=Sun
            return False
        return _in_sessions(cn_now.time(), _CAPTURE_SESSIONS)

    markets = {market_of(str(s)) for s in symbols if s}
    if cn_now.weekday() < 5:
        if MARKET_HK in markets and _in_sessions(cn_now.time(), _HK_CAPTURE_SESSIONS):
            return True
        if MARKET_CN in markets and _in_sessions(cn_now.time(), _CAPTURE_SESSIONS):
            return True
    return MARKET_US in markets and _is_us_capture_now(now)


class CircuitBreaker:
    """每源独立熔断器：连续失败 N 次后熔断。

    成功一次即清零；熔断后冷却期可恢复尝试。
    """

    def __init__(self, threshold: int = fr_config.FAIL_BREAK_THRESHOLD, cooldown_sec: int = 300) -> None:
        self._threshold = max(1, int(threshold))
        self._cooldown_sec = max(0, int(cooldown_sec))
        self._fails: dict[str, int] = {}    # source -> consecutive fails
        self._broken_until: dict[str, float] = {}  # source -> epoch seconds
        self._lock = threading.Lock()

    def is_broken(self, source: str) -> bool:
        with self._lock:
            until = self._broken_until.get(source, 0.0)
            if until and time.time() < until:
                return True
            if until and time.time() >= until:
                # 冷却期结束：允许尝试，清零计数
                self._broken_until.pop(source, None)
                self._fails.pop(source, None)
            return False

    def mark_success(self, source: str) -> None:
        with self._lock:
            self._fails.pop(source, None)
            self._broken_until.pop(source, None)

    def mark_fail(self, source: str) -> bool:
        """记录一次失败；返回是否触发熔断。"""
        with self._lock:
            cur = self._fails.get(source, 0) + 1
            self._fails[source] = cur
            if cur >= self._threshold:
                self._broken_until[source] = time.time() + self._cooldown_sec
                return True
            return False

    def stats(self) -> dict:
        with self._lock:
            return {
                "fails": dict(self._fails),
                "broken_until": dict(self._broken_until),
            }


class SymbolCollector:
    """从三个模块收集 enabled symbols 的去重集合。

    每轮调度开始前调用，避免持有过期的 symbol 列表。
    """

    def __init__(self) -> None:
        self._fetchers: list[Callable[[], list[str]]] = []

    def register(self, fetcher: Callable[[], list[str]]) -> None:
        self._fetchers.append(fetcher)

    def collect(self) -> list[str]:
        # 先按注册顺序收集每个 fetcher 的去重清单（保留分组，供超限保底分配）
        per_fetcher: list[list[str]] = []
        global_seen: set[str] = set()
        for fn in self._fetchers:
            try:
                syms = fn() or []
            except Exception as e:
                logger.warning("symbol collector fetcher %s failed: %s", fn, e)
                syms = []
            group: list[str] = []
            for s in syms:
                s = str(s or "").strip().upper()
                if s and s not in global_seen:
                    global_seen.add(s)
                    group.append(s)
            per_fetcher.append(group)

        # 限额内：保持原注册顺序（兼容既有行为与测试）
        total = sum(len(g) for g in per_fetcher)
        if total <= _MAX_BATCH_SYMBOLS:
            return [s for g in per_fetcher for s in g]

        # 超限：round-robin 按 fetcher 轮流取，保证每个模块（尤其最后注册的
        # 超买超卖）都有保底配额，不会被前面模块的 50 只直接截断而静默失效。
        out: list[str] = []
        idx = [0] * len(per_fetcher)
        while len(out) < _MAX_BATCH_SYMBOLS:
            progressed = False
            for gi, group in enumerate(per_fetcher):
                if idx[gi] < len(group):
                    out.append(group[idx[gi]])
                    idx[gi] += 1
                    progressed = True
                    if len(out) >= _MAX_BATCH_SYMBOLS:
                        break
            if not progressed:
                break
        return out


class FreeRealtimeScheduler:
    """单例调度器。线程安全；启动后一个后台线程跑完整循环。

    Usage:
        scheduler = FreeRealtimeScheduler.get_instance()
        scheduler.start()
    """

    _instance: FreeRealtimeScheduler | None = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> FreeRealtimeScheduler:
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._store = RealtimeStore(
            settings.data_dir, retention_days=fr_config.get_retention_days()
        )
        self._breakers = CircuitBreaker()
        self._collector = SymbolCollector()
        # 轮询顺序的 round-robin 指针
        self._source_idx = 0
        # 最近一次拉取诊断
        self._last_tick_ms: float = 0.0
        self._last_error: str = ""
        self._last_symbol_count: int = 0
        self._last_source: str = ""
        self._alerted_sources: set[str] = set()  # 已告警过熔断的源（避免重复推送）

    # ── 生命周期 ─────────────────────────────────────────
    def status(self) -> dict:
        with self._lock:
            running = self._running
        return {
            "running": running,
            "enabled": fr_config.get_global_enabled(),
            "interval_sec": fr_config.get_interval_sec(),
            "sources": fr_config.get_sources(),
            "trading_hours_only": fr_config.get_trading_hours_only(),
            "last_tick_ms": round(self._last_tick_ms, 0),
            "last_error": self._last_error,
            "last_symbol_count": self._last_symbol_count,
            "last_source": self._last_source,
            "breaker_stats": self._breakers.stats(),
            "store_stats": self._store.stats(),
            "modules": fr_config.snapshot()["modules"],
        }

    def register_collector(self, fetcher: Callable[[], list[str]]) -> None:
        """外部模块（持仓T/超买超卖/自选股）注册 symbol 采集回调。"""
        self._collector.register(fetcher)

    def store(self) -> RealtimeStore:
        return self._store

    def start(self) -> dict:
        with self._lock:
            if self._running:
                return {"ok": True, "already_running": True}
            if not fr_config.get_global_enabled():
                return {"ok": False, "reason": "global disabled"}
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="free-realtime-scheduler"
            )
            self._thread.start()
        logger.info("free_realtime scheduler started")
        return {"ok": True}

    def stop(self) -> dict:
        with self._lock:
            if not self._running:
                return {"ok": True, "already_stopped": True}
            self._running = False
            thread = self._thread
        if thread:
            thread.join(timeout=10)
        self._thread = None
        logger.info("free_realtime scheduler stopped")
        return {"ok": True}

    # ── 主循环 ─────────────────────────────────────────
    def _loop(self) -> None:
        # 随机起点：避免整数秒对齐（外部接口对齐 N 个客户端易触发限流）
        time.sleep(random.uniform(0.1, 1.0))
        while True:
            with self._lock:
                running = self._running
            if not running:
                break
            try:
                self._tick()
            except Exception as e:
                logger.warning("free_realtime tick failed: %s", e)
                self._last_error = str(e)
            interval = fr_config.get_interval_sec()
            slept = 0.0
            while slept < interval:
                with self._lock:
                    if not self._running:
                        break
                time.sleep(0.2)
                slept += 0.2

    def _tick(self) -> None:
        # 全局开关；用户随时关掉就立即生效
        if not fr_config.get_global_enabled():
            return
        # 收集标的（时段判断需要知道当前有哪些市场在跑）
        symbols = self._collector.collect()
        self._last_symbol_count = len(symbols)
        if not symbols:
            return
        # 抓取时段过滤（默认 True）：A 股 9:15-11:30 + 13:00-15:00，
        # 港股 9:15-12:00 + 13:00-16:00（按标的所属市场判断）
        if fr_config.get_trading_hours_only():
            now = datetime.now(CN_TZ)
            if not is_capture_now(symbols=symbols):
                return
            # 混批时只保留当前开市的标的，避免已收盘市场的过期快照落盘
            symbols = [s for s in symbols if is_symbol_capture_now(s, now)]
            if not symbols:
                return
        # 选源：交替使用未熔断的源
        sources = fr_config.get_sources()
        if not sources:
            return
        active = [s for s in sources if not self._breakers.is_broken(s)]
        if not active:
            self._last_error = "all sources broken"
            return
        # 只从支持当前批次标的的源里选（美股仅新浪支持，避免腾讯/东财误解析）
        eligible: list[tuple[str, object]] = []
        for name in active:
            try:
                candidate = get_provider(name)
            except ValueError:
                continue
            if any(candidate.supports_symbol(sym) for sym in symbols):
                eligible.append((name, candidate))
        if not eligible:
            self._last_error = "no source supports current symbols"
            return
        # round-robin 选下一个可用源
        self._source_idx %= len(eligible)
        source, provider = eligible[self._source_idx]
        self._source_idx += 1

        batch = [s for s in symbols if provider.supports_symbol(s)]
        try:
            df = provider.get_realtime(batch)
        except Exception as e:
            self._last_error = f"{source} fetch failed: {e}"
            broken = self._breakers.mark_fail(source)
            if broken:
                self._on_circuit_break(source, "fetch exception")
            return

        if df.is_empty():
            broken = self._breakers.mark_fail(source)
            if broken:
                self._on_circuit_break(source, "empty response")
            return

        # 成功 → 清零 + 落盘 + 通知模块
        self._breakers.mark_success(source)
        self._last_tick_ms = time.time() * 1000
        self._last_source = source
        self._last_error = ""
        self._store.append(df, kind="real")
        # 惰性清理：每天落盘后顺带清理
        # 注意：此处不每轮调用 prune，避免 IO 抢占；改为调用方按需触发
        self._dispatch_to_modules(df)

    # ── 模块派发 ───────────────────────────────────────
    def _dispatch_to_modules(self, df) -> None:
        """把最新报价广播给已注册的模块评估器（持仓T/超买超卖/自选股）。"""
        self._dispatch(df, "real")

    def _dispatch(self, df, source: str) -> None:
        """按数据来源（real/mock）广播给模块回调。

        回调签名在注册时用 inspect.signature 判定（1 参 = 旧签名 callback(df)，
        2 参 = callback(df, source)），运行期按记录调用——不再用 TypeError
        试错区分，避免掩盖回调内部真实的 TypeError 且副作用执行两遍。
        """
        for callback, arity in self._module_callbacks:
            try:
                if arity >= 2:
                    callback(df, source)
                else:
                    callback(df)
            except Exception as e:
                logger.warning("module callback %s failed: %s", callback, e)

    def dispatch_mock(self, df) -> None:
        """mock 循环调用：把虚拟 tick 广播给模块回调（source="mock"）。"""
        self._dispatch(df, "mock")

    _module_callbacks: ClassVar[list] = []  # 类级共享，元素为 (callback, arity)

    @classmethod
    def register_module_callback(cls, callback: Callable) -> None:
        """注册模块评估回调。模块在启动时调用一次即可（按 callback 去重）。"""
        if any(cb is callback for cb, _ in cls._module_callbacks):
            return
        try:
            import inspect

            sig = inspect.signature(callback)
            arity = sum(
                1 for p in sig.parameters.values()
                if p.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            )
        except (TypeError, ValueError):
            arity = 1
        cls._module_callbacks.append((callback, arity))

    # ── 标的收集 ───────────────────────────────────────
    def collect_symbols(self) -> list[str]:
        """公共标的收集入口：合并各模块 collector 的 enabled 标的（去重）。"""
        if self._collector is None:
            return []
        try:
            return self._collector.collect()
        except Exception as e:
            logger.warning("collect_symbols failed: %s", e)
            return []

    # ── 熔断告警 ───────────────────────────────────────
    def _on_circuit_break(self, source: str, reason: str) -> None:
        """连续失败触发熔断 → 复用 review_push_channels 推送告警。"""
        msg = (
            f"免费实时行情源 {source} 连续 {fr_config.FAIL_BREAK_THRESHOLD} 次失败 "
            f"(原因: {reason})，已暂停该源 5 分钟。请检查接口可用性。"
        )
        logger.warning("free_realtime breaker tripped: %s", msg)
        if source in self._alerted_sources:
            return
        self._alerted_sources.add(source)
        # 复用 daily_pipeline 的推送通道
        try:
            from app.services import preferences, webhook_adapter

            channels = preferences.get_review_push_channels()
            for ch in channels:
                if ch == "feishu":
                    url = preferences.get_feishu_webhook_url()
                    if not url:
                        continue
                    secret = preferences.get_feishu_webhook_secret()
                    webhook_adapter.send_feishu_card(
                        url, "免费实时行情告警", f"数据源 {source}", msg, secret
                    )
                elif ch == "wecom":
                    url = preferences.get_wecom_webhook_url()
                    if not url:
                        continue
                    webhook_adapter.send_wecom_markdown(url, "免费实时行情告警", msg)
        except Exception as e:
            logger.warning("free_realtime alert failed: %s", e)

    def reset_alert(self, source: str) -> None:
        """源恢复后允许重新告警。"""
        self._alerted_sources.discard(source)


# ── 启动钩子（供 main.py 或扩展 startup 调用） ─────────────────
def auto_start_if_enabled() -> None:
    """服务启动时调用：仅当全局开关开启且至少有一个 source 时启动。"""
    scheduler = FreeRealtimeScheduler.get_instance()
    if not fr_config.get_global_enabled():
        return
    if not fr_config.get_sources():
        return
    scheduler.start()


def now_ms() -> int:
    return int(datetime.now(CN_TZ).timestamp() * 1000)


def empty_df():
    return empty_realtime_df()
