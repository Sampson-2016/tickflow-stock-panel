"""持仓 T 操作信号 —— 基于统一免费实时行情的盘中提示。

定位:
  - 项目核心监控体系 (MonitorRuleEngine + 数据源插件化) 走 TickFlow,
    适合有 TickFlow 订阅的策略/选股/回测场景。
  - 本模块为独立轻量通道: 行情统一走 free_realtime provider 层
    (新浪/腾讯/东财 + mock)，给持仓 T 跑盘中 T 操作提示, 推送飞书群机器人。
  - 不入 enriched pipeline, 不写 parquet, 不进 MonitorRuleEngine,
    完全独立, 失败不污染主流程。

L2 扩展: 文件落在 backend/app/custom/, 由 app.extensions.loader 自动发现,
不需要改 app/main.py。

历史说明: 原 easyquotation 拉取路径已移除（2026-10-25），持仓 T 仅由
统一行情驱动（real 主调度器 + mock 测试页循环注入），目录/扩展 ID
保留原名仅为兼容前端 import 路径与扩展注册 ID。

2026-12-20 信号准确度优化:
  1. 跨日状态清零: 评估器价格/量窗口按交易日重置 (_day_key),
     SignalGate 传入 day, 跨日自动复位, 今日首报不再被昨日状态吞掉。
  2. 分钟 bar 归约: IntradayKlineStore 升级为 1 分钟 OHLC + 分钟成交量差分,
     并跨日持久化 (user_data/t_minute_bars/), 支撑真量比与波动率指标。
  3. 真量比: 有分钟历史时用「今日分钟量 ÷ 过去 5 日同时段分钟均量」,
     历史不足时回退原轮询窗口口径。
  4. 波动率归一化: VWAP 回归阈值自适应 (基准 % 与近 30 bar 偏离标准差取大)。
  5. 共振打分: 各策略输出 0-100 分 (阈值处=60), 调度器侧按 side 聚合:
     total = 最高分 + 0.35 × 其余分; total >= signal_score_threshold 才推送,
     单策略独走需要更高强度 (阈值处 60 分恰好可推, 弱信号被抑制)。
  6. regime 过滤: 趋势日抑制回归类策略 (vwap/rsi), 震荡日抑制顺势突破;
     时段加权 (按标的市场): 早盘开市后 30 分钟 ×0.8, 尾盘收盘前 30 分钟 ×1.1。
     二者均需分钟 bar 预热 (≥5/20 根) 后生效, 避免冷启动误伤。
  7. 主动买卖流 (tick rule): 近 5 根分钟 bar 按 (收-开) 方向给成交量定符号,
     流向与信号 side 同向加分、反向减分。
  8. 胜率反馈闭环: 信号落库后用分钟 bar 回看 +5/+15/+30 分钟前向收益,
     +15 分钟方向命中 (±0.3%) 记 hit; 近期胜率 <35% 的 (标的,策略) 组合
     打分 ×0.3 自动降权, >60% ×1.15; GET /stats 输出统计。
  9. 推送失败回滚: send_feishu_card 失败时恢复闸门快照, 下一轮重新放行,
     信号不再因推送失败而永久丢失。
 10. 双链路互斥: 调度器开始喂数据时自动停掉 /start 兜底自轮询线程;
     统一行情 position_t 开关开启时 /start 直接 409。

已知限制:
  - 无。港股已由统一行情 provider 支持，评估与信号按标的所属市场时段运行。
  - POST /start 保留为「统一行情不可用时的手动兜底自轮询」路径，
    正常情况应由调度器回调 (on_realtime_df) 驱动；两者互斥见上第 10 条。
  - 分钟 bar 分时图粒度为 1 分钟（同一分钟内多次拉取合并为 OHLC），
    非「每 3s 一个点」。
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

logger = logging.getLogger(__name__)

# ── 复用项目现有能力 (不重复实现) ───────────────────────────────
from app.config import settings  # noqa: E402
from app.extensions import (  # noqa: E402
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtensionContext,
)
from app.markets import (  # noqa: E402
    CN_TZ,
    US_TZ,
    current_trade_date,
    is_symbol_trading_now,
    market_of,
    trade_date_of_ms,
)
from app.services.free_realtime import config as fr_config  # noqa: E402
from app.services.free_realtime import intraday_vwap as vw  # noqa: E402
from app.services.free_realtime.signal_gate import SignalGate  # noqa: E402
from app.services.free_realtime.vwap_book import CycleBook, Registration  # noqa: E402
from app.services.free_realtime.vwap_iopv import Reference  # noqa: E402
from app.services.free_realtime.vwap_replay import Replay, net_at, replay, session_end  # noqa: E402
from app.services.free_realtime.vwap_risk import Risk, plan  # noqa: E402

# ================================================================
# 配置
# ================================================================

DEFAULT_CONFIG: dict[str, Any] = {
    "trade_mode": "base",
    "risk": Risk().model_dump(),
    "managed_vwap": True,
    "interval_sec": 3,
    "price_change_pct_threshold": 3.0,
    "volume_ratio_threshold": 5.0,
    "big_order_imbalance_threshold": 0.5,
    "cooldown_seconds": 90,
    "trading_hours_only": True,
    "auto_push_to_feishu": False,
    # 策略选项: 盘中实时计算哪些信号算法 (空列表 = 全部禁用, 只攒分时不推信号)
    # 震荡回归与趋势回踩分别确认，避免同类指标重复触发。
    "strategies": list(vw.KINDS),
    # 共振打分阈值: 聚合总分 (最高分 + 0.35×其余) 达到才推送; 0 = 不过滤 (全推候选)
    "signal_score_threshold": 60,
    # regime 过滤: 趋势日抑制回归类 / 震荡日抑制顺势类
    "regime_filter": True,
    # 时段加权: 早盘降分防噪音, 尾盘加分抓趋势
    "session_weight": True,
    # 同标的跨方向最小间隔 (秒): 买入/卖出信号互不共用闸门 key,
    # 没有全局间隔时震荡行情会几分钟内买卖来回打脸; 0 = 关闭。
    "min_symbol_interval_sec": 300,
    # -1 按市场分时释放，0 不限，正整数沿用固定日上限。
    "max_daily_signals_per_symbol": -1,
    # 单标的覆盖: {"588330.SH": {"price_change_pct_threshold": 1.5, ...}}
    # 仅覆盖 PER_SYMBOL_CONFIG_KEYS 中的键, 生效优先级 单标的 > 全局
    "symbol_overrides": {},
}

# 可单标的覆盖的字段 (轮询间隔/交易时段是全局运行级配置, 不在此列)
PER_SYMBOL_CONFIG_KEYS = frozenset({
    "trade_mode", "trade_asset", "trade_lot", "cross_border",
    "price_change_pct_threshold",
    "volume_ratio_threshold",
    "big_order_imbalance_threshold",
    "strategies",
    "signal_score_threshold",
    "cooldown_seconds",
    "min_symbol_interval_sec",
    "max_daily_signals_per_symbol",
    "regime_filter",
    "session_weight",
    "auto_push_to_feishu",
})

# 字段白名单, PUT /config 时过滤未知字段 (fail-closed, 避免外部误传)
CONFIG_KEYS = frozenset(DEFAULT_CONFIG.keys())


def _config_path() -> Path:
    p = settings.data_dir / "user_data" / "t_signal_config.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# 配置内存缓存: key=(绝对路径) -> (mtime_ns, cfg)。
# _tick/调度器回调每 3s 一次、status 前端每 5~15s 轮询一次, 都会 load_config,
# 磁盘读+JSON 解析纯属浪费; 用 mtime_ns 判变更, 外部改文件也能即时生效。
_CONFIG_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}


def load_config() -> dict[str, Any]:
    """读取磁盘配置 (带 mtime 内存缓存), 缺失字段补默认 (迁移友好)。

    v1 配置的 enabled 字段被丢弃 — 持仓 T 模块改用「每只标的独立 enabled」,
    全局 enabled 已无意义 (添加第一个标的并启用即开始评估)。
    """
    p = _config_path()
    key = str(p)
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        mtime = -1
    hit = _CONFIG_CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return dict(hit[1])

    cfg = dict(DEFAULT_CONFIG)
    if mtime >= 0:
        try:
            stored = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for k in CONFIG_KEYS:
                    if k in stored:
                        cfg[k] = stored[k]
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("t_signal config load failed: %s", e)
    _CONFIG_CACHE[key] = (mtime, cfg)
    return dict(cfg)


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """合并未指定字段后校验落盘, 返回过滤后的完整配置; 同步刷新内存缓存。

    未提供的键沿用当前磁盘配置, 避免局部更新 (如只改全局阈值) 抹掉
    symbol_overrides 等字段; 未知字段丢弃。
    """
    cleaned = load_config()
    if isinstance(cfg.get("risk"), dict):
        cfg = {**cfg, "risk": {**cleaned["risk"], **cfg["risk"]}}
    cleaned.update({k: cfg[k] for k in CONFIG_KEYS if k in cfg})
    cleaned["risk"] = Risk.model_validate(cleaned["risk"]).model_dump()
    _validate_config_fields(cleaned)
    cleaned["symbol_overrides"] = _validate_symbol_overrides(cleaned["symbol_overrides"])
    if cleaned["trade_mode"] == "day" or any(
        ov.get("trade_mode") == "day" for ov in cleaned["symbol_overrides"].values()
    ):
        cleaned["managed_vwap"] = True
    p = _config_path()
    p.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        _CONFIG_CACHE[str(p)] = (p.stat().st_mtime_ns, dict(cleaned))
    return cleaned


def reset_config() -> dict[str, Any]:
    """恢复默认配置 (含清空单票覆盖) 并落盘, 返回恢复后的完整配置。"""
    return save_config(copy.deepcopy(DEFAULT_CONFIG))


# ================================================================
# 信号模型
# ================================================================

# kind: 涨跌幅阈值 / 量比异动 / 买卖盘失衡 / VWAP均价回归 / RSI极值 / 分时区间突破 /
#       日内网格 / 布林带回归 / 开盘区间突破 / 日内高低点 / 量价背离
KIND_PRICE = "price_change"
KIND_VOLUME = "volume_surge"
KIND_BIG_ORDER = "big_order_imbalance"
KIND_VWAP_REVERT = "vwap_revert"
KIND_RSI_EXTREME = "rsi_extreme"
KIND_RANGE_BREAK = "range_break"
KIND_GRID = "grid"
KIND_BOLL_REVERT = "boll_revert"
KIND_ORB = "opening_range_break"
KIND_DAY_EXTREME = "day_extreme"
KIND_VOL_DIVERGENCE = "volume_divergence"
STRATEGY_KINDS = (
    *vw.KINDS,
    KIND_PRICE, KIND_VOLUME, KIND_BIG_ORDER, KIND_VWAP_REVERT, KIND_RSI_EXTREME, KIND_RANGE_BREAK,
    KIND_GRID, KIND_BOLL_REVERT, KIND_ORB, KIND_DAY_EXTREME, KIND_VOL_DIVERGENCE,
)
KIND_LABELS = {
    "vwap_z": "VWAP标准化回归", "vwap_pullback": "VWAP顺势回踩",
    KIND_PRICE: "涨跌幅阈值",
    KIND_VOLUME: "量比异动",
    KIND_BIG_ORDER: "买卖盘失衡",
    KIND_VWAP_REVERT: "VWAP均价回归",
    KIND_RSI_EXTREME: "RSI极值反转",
    KIND_RANGE_BREAK: "分时区间突破",
    KIND_GRID: "日内网格",
    KIND_BOLL_REVERT: "布林带回归",
    KIND_ORB: "开盘区间突破",
    KIND_DAY_EXTREME: "日内高低点",
    KIND_VOL_DIVERGENCE: "量价背离",
}
KIND_SEVERITY = {
    "vwap_z": "medium", "vwap_pullback": "medium",
    KIND_PRICE: "high",
    KIND_VOLUME: "medium",
    KIND_BIG_ORDER: "medium",
    KIND_VWAP_REVERT: "medium",
    KIND_RSI_EXTREME: "medium",
    KIND_RANGE_BREAK: "high",
    KIND_GRID: "medium",
    KIND_BOLL_REVERT: "medium",
    KIND_ORB: "high",
    KIND_DAY_EXTREME: "medium",
    KIND_VOL_DIVERGENCE: "medium",
}
# regime 过滤分组: 趋势日压回归类, 震荡日压顺势类 (见 SignalEvaluator._apply_context)
MEAN_REVERT_KINDS = (
    "vwap_z",
    KIND_VWAP_REVERT, KIND_RSI_EXTREME, KIND_BOLL_REVERT,
    KIND_GRID, KIND_DAY_EXTREME, KIND_VOL_DIVERGENCE,
)
TREND_FOLLOW_KINDS = ("vwap_pullback", KIND_RANGE_BREAK, KIND_ORB)
OPENING_GUARD_MINUTES = 30  # 开盘后前 30 分钟均值回归类需短线拐头确认 (到 10:00 止)
# 同方向波段滞回: 同向重复提示需价格继续顺方向走出足够波段 (替代纯时间冷却)
SWING_ATR_MULT = 0.8
SWING_MIN_PCT_FLOOR = 0.3
SWING_MIN_PCT_CAP = 1.5
SWING_FALLBACK_PCT = 0.5
# 反向翻转滞回: 同一标的由买转卖(或反之)需价格顺新方向走出足够波段
# (随标的波动率自适应, 上限 1.5%) 或分数明显更高; 低波 ETF 不再被 1.5% 死阈值锁死
REVERSE_FLIP_MIN_PCT = 1.5
REVERSE_FLIP_SCORE_MARGIN = 15.0
# 高置信门槛: 达到该分数或由多策略共振的信号推送/大图标, 其余仅标注观察
HIGH_CONFIDENCE_SCORE = 75.0
# 日线定调: 用截至前一交易日的 20 根日线 MA5/MA20 判断趋势, 给盘中信号做方向偏置
DAILY_REGIME_BARS = 20
# 阈值按近 20 日收益率波动率自适应: 高波动股避免把正常波动误判单边,
# 低波动标的仍保留最小阈值; 强单边阈值随趋势阈值放大并设下限。
DAILY_VOL_BARS = 20
DAILY_TREND_VOL_MULT = 0.8
DAILY_TREND_THRESHOLD_MIN_PCT = 0.75
DAILY_TREND_THRESHOLD_MAX_PCT = 4.0
DAILY_STRONG_TREND_VOL_MULT = 1.8
DAILY_STRONG_TREND_MIN_PCT = 2.5
DAILY_COUNTER_PENALTY = 0.85          # 普通单边趋势下逆势候选轻降权 (保留高分做T)
DAILY_STRONG_COUNTER_PENALTY = 0.7    # 强单边趋势下逆势候选降权 (极端高分仍可做T)
INTRADAY_COUNTER_PENALTY = 0.85       # 盘中趋势日逆势均值回归轻降权
CONTEXT_TREND_REVERT_PENALTY = 0.9    # 语境层趋势日回归类轻降权
# 辅助节奏/位置: 5 日涨跌看短线动能, 60 日收盘区间位置看高位/低位
DAILY_MOMENTUM_BARS = 5
DAILY_MOMENTUM_STRONG_PCT = 3.0
DAILY_POSITION_BARS = 60
DAILY_HIGH_POSITION_PCT = 80.0
DAILY_LOW_POSITION_PCT = 20.0
DAILY_FETCH_DAYS = 120                # 自然日窗口, 保证可覆盖 60 个交易日
DAILY_CACHE_TTL_SEC = 600.0
DAILY_STALE_BUSINESS_DAYS = 12
_DAILY_REGIME_CACHE: dict[tuple[int, str, str], tuple[float, dict[str, Any]]] = {}
_DAILY_REGIME_LOCK = threading.Lock()

DAILY_REGIME_META: dict[str, dict[str, str]] = {
    "trend_up": {
        "label": "日线单边上涨",
        "action": "当前更适合低吸回补、持有待涨，谨慎先卖后买（避免卖飞）",
        "preferred_side": "buy",
    },
    "trend_down": {
        "label": "日线单边下跌",
        "action": "当前更适合反弹减仓/先卖后买（必要时降仓空仓），谨慎低吸（避免越买越套）",
        "preferred_side": "sell",
    },
    "range": {
        "label": "日线区间震荡",
        "action": "当前适合区间内双向低吸高抛",
        "preferred_side": "",
    },
    "unknown": {
        "label": "日线数据不足",
        "action": "暂不按日线定调，仅参考盘中信号",
        "preferred_side": "",
    },
}


@dataclass
class TSignal:
    kind: str
    symbol: str
    name: str
    ts_ms: int
    price: float
    prev_close: float
    change_pct: float
    detail: str            # 单条命中规则的详细描述 (用于卡片正文)
    severity: str           # high / medium
    source: str = "real"    # "real" 真实行情 / "mock" 测试页虚拟行情
    side: str = ""          # 操作倾向: "buy" 买入 / "sell" 卖出 / "" 无方向 (量比等)
    score: float = 0.0      # 共振打分: 0-100, 阈值处=60 (聚合信号为总分)
    kinds: list[str] = field(default_factory=list)  # 聚合信号: 参与共振的策略 kind 列表 (按分数降序)
    gate_level: int = 0     # 恶化档位: 每再深一档 → 闸门升级重报 (分批 BS 场景); 0=无跨档
    daily_regime: str = ""  # 日线定调: trend_up/trend_down/range; 空=未取得
    daily_hint: str = ""    # 日线操作提示文案 (随列表详情/推送展示)

    proposal: dict | None = None
    phase: str = ""  # 旧记录为空，人工登记前只表示开仓或退出提示

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ================================================================
# Symbol 转换: 项目格式 <-> easyquotation 格式
# ================================================================

_CN_EXCHANGE_PREFIX = {".SH": "sh", ".SZ": "sz", ".BJ": "bj"}


def to_cn_key(symbol: str) -> str | None:
    """A 股项目 symbol -> easyquotation 新浪 key, 不支持的格式返回 None。"""
    s = symbol.strip().upper()
    for suffix, prefix in _CN_EXCHANGE_PREFIX.items():
        if s.endswith(suffix):
            code = s[: -len(suffix)]
            return f"{prefix}{code}"
    return None


def to_hk_key(symbol: str) -> str | None:
    """港股项目 symbol (00700.HK) -> easyquotation 腾讯 key (00700), 不支持返回 None。"""
    s = symbol.strip().upper()
    if s.endswith(".HK"):
        return s[: -3]
    return None


def is_a_stock(symbol: str) -> bool:
    """仅 A 股 (排除港美股、指数、ETF)。"""
    try:
        return market_of(symbol) == "cn" and symbol.endswith((".SH", ".SZ", ".BJ"))
    except Exception:
        return False


def is_hk_stock(symbol: str) -> bool:
    """仅港股 (.HK 后缀, 港股通 A 股标的也算 A 股, 不算港股)。"""
    try:
        return market_of(symbol) == "hk" and symbol.endswith(".HK")
    except Exception:
        return False


def is_us_stock(symbol: str) -> bool:
    """仅美股 (.US 后缀)。"""
    try:
        return market_of(symbol) == "us" and symbol.strip().upper().endswith(".US")
    except Exception:
        return False


def is_supported_symbol(symbol: str) -> bool:
    """项目当前支持的市场: A 股 + 港股 + 美股。"""
    return is_a_stock(symbol) or is_hk_stock(symbol) or is_us_stock(symbol)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_config_fields(values: dict[str, Any], prefix: str = "") -> None:
    """校验配置字段类型/范围; prefix 用于单标的覆盖的错误定位。"""
    def name(k: str) -> str:
        return f"{prefix}{k}"

    if values.get("trade_mode", "base") not in ("base", "day"):
        raise ValueError("交易模式无效")
    if values.get("trade_asset", "stock") not in ("stock", "etf", "etf_t0", "bond"):
        raise ValueError("品种无效")
    if "cross_border" in values and not isinstance(values["cross_border"], bool):
        raise ValueError("跨境标记无效")
    if "trade_lot" in values and (type(values["trade_lot"]) is not int or not 1 <= values["trade_lot"] <= 100000):
        raise ValueError("每手数量无效")
    if "interval_sec" in values:
        v = values["interval_sec"]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"{name('interval_sec')} 必须是 >= 1 的整数")
    for k in ("price_change_pct_threshold", "volume_ratio_threshold", "big_order_imbalance_threshold"):
        if k in values:
            v = values[k]
            if not _is_number(v) or v <= 0 or v > 1000:
                raise ValueError(f"{name(k)} 必须是 > 0 的数字")
    if "cooldown_seconds" in values:
        v = values["cooldown_seconds"]
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 3600:
            raise ValueError(f"{name('cooldown_seconds')} 必须是 0..3600 的整数")
    for k in ("managed_vwap", "trading_hours_only", "auto_push_to_feishu", "regime_filter", "session_weight"):
        if k in values and not isinstance(values[k], bool):
            raise ValueError(f"{name(k)} 必须是 bool")
    if "signal_score_threshold" in values:
        v = values["signal_score_threshold"]
        if not _is_number(v) or not 0 <= v <= 100:
            raise ValueError(f"{name('signal_score_threshold')} 必须是 0..100 的数字")
    for k, lo, hi in (("min_symbol_interval_sec", 0, 3600), ("max_daily_signals_per_symbol", -1, 1000)):
        if k in values:
            v = values[k]
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                raise ValueError(f"{name(k)} 必须是 {lo}..{hi} 的整数")
    if "strategies" in values:
        strategies = values["strategies"]
        if not isinstance(strategies, list) or any(s not in STRATEGY_KINDS for s in strategies):
            raise ValueError(f"{name('strategies')} 必须是 {list(STRATEGY_KINDS)} 的子集")


def _validate_symbol_overrides(raw: Any) -> dict[str, dict[str, Any]]:
    """规范化并校验单标的覆盖: 标的 key 转大写, 非可覆盖字段静默忽略, 空覆盖不保留。"""
    if not isinstance(raw, dict):
        raise ValueError("symbol_overrides 必须是对象")
    out: dict[str, dict[str, Any]] = {}
    for sym, ov in raw.items():
        key = str(sym).strip().upper()
        if not key or not is_supported_symbol(key):
            raise ValueError(f"symbol_overrides 含不支持的标的: {sym}")
        if not isinstance(ov, dict):
            raise ValueError(f"symbol_overrides[{key}] 必须是对象")
        clean = {k: v for k, v in ov.items() if k in PER_SYMBOL_CONFIG_KEYS}
        if ((market_of(key) == "us" and clean.get("trade_asset", "stock") != "stock")
                or (market_of(key) == "hk" and clean.get("trade_asset", "stock") not in ("stock", "etf"))):
            raise ValueError("品种与市场不匹配")
        _validate_config_fields(clean, prefix=f"symbol_overrides[{key}].")
        if clean:
            out[key] = clean
    return out


# 每个市场开盘首小时、中段、收盘前一小时分别新增的额度。
_MARKET_BUDGET = {"cn": (3, 3, 2), "hk": (3, 4, 3), "us": (4, 5, 3)}


def signal_budget(symbol: str, ts_ms: int, configured: int) -> tuple[int, int, str | None]:
    """返回截至当前的累计上限、全天上限和下次释放时间（交易所当地）。"""
    if configured != -1:
        return configured, configured, None
    market = market_of(symbol)
    early, middle, late = _MARKET_BUDGET[market]
    total = early + middle + late
    sessions = vw.sessions(symbol, vw.local(symbol, ts_ms).date())
    middle_start = sessions[0][0] + 60
    late_start = sessions[-1][1] - 60
    dt = vw.local(symbol, ts_ms)
    minute = dt.hour * 60 + dt.minute
    # 美东凌晨四点前仍属于上一交易日，不重新发放早盘额度。
    if market == "us" and dt.date() != trade_date_of_ms(ts_ms, symbol):
        minute += 1440
    for boundary, cap in ((middle_start, early), (late_start, early + middle)):
        if minute < boundary:
            return cap, total, f"{boundary // 60:02d}:{boundary % 60:02d}"
    return total, total, None


def resolve_symbol_config(cfg: dict[str, Any], symbol: str) -> dict[str, Any]:
    """生效配置 = 全局配置叠加该标的覆盖 (单标的优先, 未覆盖字段回落全局)。"""
    overrides = cfg.get("symbol_overrides")
    if not isinstance(overrides, dict) or not overrides:
        return cfg
    ov = overrides.get(str(symbol).strip().upper())
    if not isinstance(ov, dict) or not ov:
        return cfg
    merged = dict(cfg)
    for k in PER_SYMBOL_CONFIG_KEYS:
        if k in ov:
            merged[k] = ov[k]
    return merged


# ================================================================
# ================================================================
# 行情拉取 — 统一走 free_realtime provider 层 (sina/tencent/eastmoney)
# 原 easyquotation 拉取路径已移除; 持仓T 仅由统一行情驱动
# ================================================================

class QuoteFetcher:
    """基于 free_realtime provider 的行情拉取; 对调用方暴露统一的 fetch(symbols) 接口。

    返回 {项目symbol: quote_dict}，字段对齐原 easyquotation 输出口径:
      now/open/high/low/volume/amount/bid1_price/ask1_price/...
    """

    def __init__(self) -> None:
        self.last_error: str = ""
        self.last_fetch_ms: float = 0.0

    def fetch(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        from app.data_providers.free_realtime.registry import get_provider

        if not symbols:
            return {}
        out: dict[str, dict[str, Any]] = {}
        try:
            # 轮换源在主调度器已做；此兼容路径直接用首个勾选源
            source = fr_config.get_sources()[0] if fr_config.get_sources() else "sina"
            df = get_provider(source).get_realtime(symbols)
        except Exception as e:
            self.last_error = f"free_realtime fetch failed: {e}"
            logger.warning(self.last_error)
            return {}
        if df.is_empty():
            self.last_error = "free_realtime fetch empty"
            return {}
        self.last_fetch_ms = time.time() * 1000
        self.last_error = ""
        for row in df.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            if sym:
                out[sym] = row
        return out


# ================================================================
# 评估器: 多策略候选信号 + 共振打分
# ================================================================

def _safe_float(value: Any) -> float | None:
    """宽松转 float；None/非法/NaN/inf 一律返回 None（模块级，供 evaluator 与 store 共用）。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _minute_of_day(ts_ms: int, symbol: str = "") -> int | None:
    """时间戳 → 交易所当地分钟序号。"""
    try:
        dt = vw.local(symbol, ts_ms)
    except (OSError, OverflowError, ValueError):
        return None
    return dt.hour * 60 + dt.minute


# ================================================================
# 日线定调: 截至前一交易日的 20 根日线判断趋势, 给盘中 T 信号做方向偏置
# ================================================================

def _get_repo_from_app():
    """从 FastAPI app.state 取 KlineRepository; 测试/未初始化环境返回 None。"""
    try:
        from app.main import app

        return getattr(app.state, "repo", None)
    except Exception:
        return None


def _coerce_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _daily_business_days_between(start: date, end: date) -> int:
    """(start, end] 区间的工作日数, 用于校验日线新鲜度。"""
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


def _unknown_daily_regime(
    symbol: str, as_of: str, bars: int = 0, last_date: str = ""
) -> dict[str, Any]:
    meta = DAILY_REGIME_META["unknown"]
    return {
        "symbol": symbol,
        "as_of": as_of,
        "last_date": last_date,
        "bars": bars,
        "regime": "unknown",
        "strength": "",
        "label": meta["label"],
        "action": meta["action"],
        "summary": f"{meta['label']}，{meta['action']}",
        "preferred_side": "",
        "ma5": None,
        "ma20": None,
        "spread_pct": None,
        "close": None,
        "vol20_pct": None,
        "trend_threshold_pct": None,
        "strong_threshold_pct": None,
        "momentum5_pct": None,
        "position60_pct": None,
    }


def _daily_volatility_pct(closes: list[float]) -> float | None:
    """近 DAILY_VOL_BARS 个交易日收益率的标准差 (%), 样本不足返回 None。"""
    recent = closes[-(DAILY_VOL_BARS + 1):]
    returns = [
        (cur - prev) / prev * 100.0
        for prev, cur in pairwise(recent)
        if prev > 0
    ]
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / len(returns)
    return math.sqrt(var)


def _daily_trend_thresholds(closes: list[float]) -> tuple[float, float, float | None]:
    """返回 (趋势阈值, 强单边阈值, 20 日波动率), 均以 MA5-MA20 偏离百分比计。"""
    vol_pct = _daily_volatility_pct(closes)
    if vol_pct is None:
        trend = DAILY_TREND_THRESHOLD_MIN_PCT
    else:
        trend = _clamp(
            vol_pct * DAILY_TREND_VOL_MULT,
            DAILY_TREND_THRESHOLD_MIN_PCT,
            DAILY_TREND_THRESHOLD_MAX_PCT,
        )
    strong = max(DAILY_STRONG_TREND_MIN_PCT, trend * DAILY_STRONG_TREND_VOL_MULT)
    return trend, strong, vol_pct


def _classify_daily_regime(
    symbol: str, as_of: str, closes: list[float], last_date: date | None
) -> dict[str, Any]:
    """MA5 相对 MA20 的偏离定调, 阈值按近 20 日波动率自适应。

    偏离超过趋势阈值判上涨/下跌, 否则震荡; 超过强单边阈值标 strong,
    用于更严格地过滤逆势方向。另计算 5 日涨跌(短线动能)与 60 日收盘
    区间位置, 用于细化操作提示文案。
    """
    last_iso = last_date.isoformat() if last_date else ""
    if len(closes) < DAILY_REGIME_BARS:
        return _unknown_daily_regime(symbol, as_of, bars=len(closes), last_date=last_iso)
    window = closes[-DAILY_REGIME_BARS:]
    ma5 = sum(window[-5:]) / 5.0
    ma20 = sum(window) / 20.0
    if ma20 <= 0:
        return _unknown_daily_regime(symbol, as_of, bars=len(closes), last_date=last_iso)
    spread_pct = (ma5 - ma20) / ma20 * 100.0
    trend_threshold, strong_threshold, vol20_pct = _daily_trend_thresholds(closes)
    if spread_pct >= trend_threshold:
        regime = "trend_up"
    elif spread_pct <= -trend_threshold:
        regime = "trend_down"
    else:
        regime = "range"
    if regime in ("trend_up", "trend_down") and abs(spread_pct) >= strong_threshold:
        strength = "strong"
    else:
        strength = "normal" if regime != "range" else ""

    momentum5_pct: float | None = None
    if len(closes) >= DAILY_MOMENTUM_BARS + 1:
        base = closes[-(DAILY_MOMENTUM_BARS + 1)]
        if base > 0:
            momentum5_pct = (closes[-1] - base) / base * 100.0
    position60_pct: float | None = None
    if len(closes) >= DAILY_POSITION_BARS:
        w60 = closes[-DAILY_POSITION_BARS:]
        hi, lo = max(w60), min(w60)
        position60_pct = (closes[-1] - lo) / (hi - lo) * 100.0 if hi > lo else 50.0

    meta = DAILY_REGIME_META[regime]
    suffixes: list[str] = []
    if regime == "trend_up":
        if momentum5_pct is not None and momentum5_pct <= -DAILY_MOMENTUM_STRONG_PCT:
            suffixes.append("5日动能转弱，等回踩企稳再低吸")
        if position60_pct is not None and position60_pct >= DAILY_HIGH_POSITION_PCT:
            suffixes.append("60日位置偏高，已累积较大涨幅，避免追涨，等待回踩再低吸")
    elif regime == "trend_down":
        if momentum5_pct is not None and momentum5_pct >= DAILY_MOMENTUM_STRONG_PCT:
            suffixes.append("5日出现反弹动能，优先反弹减仓，不追高")
        if position60_pct is not None and position60_pct <= DAILY_LOW_POSITION_PCT:
            suffixes.append("60日位置虽偏低，但下跌趋势未改，避免一次性重仓抄底，等止跌企稳再考虑低吸")
    action = meta["action"]
    if suffixes:
        action = f"{action}；{'；'.join(suffixes)}"
    summary = f"{meta['label']}，{action}"
    return {
        "symbol": symbol,
        "as_of": as_of,
        "last_date": last_iso,
        "bars": len(closes),
        "regime": regime,
        "strength": strength,
        "label": meta["label"],
        "action": action,
        "summary": summary,
        "preferred_side": meta["preferred_side"],
        "ma5": round(ma5, 3),
        "ma20": round(ma20, 3),
        "spread_pct": round(spread_pct, 2),
        "close": round(window[-1], 3),
        "vol20_pct": round(vol20_pct, 2) if vol20_pct is not None else None,
        "trend_threshold_pct": round(trend_threshold, 2),
        "strong_threshold_pct": round(strong_threshold, 2),
        "momentum5_pct": round(momentum5_pct, 2) if momentum5_pct is not None else None,
        "position60_pct": round(position60_pct, 1) if position60_pct is not None else None,
    }


def daily_regime_for_symbol(
    symbol: str,
    as_of: str | date,
    repo: Any = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """按 as_of 交易日定调日线行情 (严格使用 date < as_of 的已完成日线)。

    A 股优先读仓库 enriched 日线 (前复权 close), 港股/缺失时回退原始日线。
    结果按 (repo, symbol, as_of) 缓存 10 分钟, 避免实时评估每轮扫盘。
    """
    sym = str(symbol or "").strip().upper()
    as_of_date = _coerce_date(as_of) or datetime.now().date()
    as_of_str = as_of_date.isoformat()
    if repo is None:
        return _unknown_daily_regime(sym, as_of_str)

    cache_key = (id(repo), sym, as_of_str)
    now_t = time.time() if now_ts is None else float(now_ts)
    with _DAILY_REGIME_LOCK:
        cached = _DAILY_REGIME_CACHE.get(cache_key)
    if cached is not None:
        ttl = DAILY_CACHE_TTL_SEC if cached[1].get("regime") != "unknown" else 60.0
        if now_t - cached[0] < ttl:
            return dict(cached[1])

    end = as_of_date - timedelta(days=1)
    start = end - timedelta(days=DAILY_FETCH_DAYS)
    df = None
    if market_of(sym) == "cn":
        asset_type = "stock"
        resolver = getattr(repo, "resolve_asset_type", None)
        if callable(resolver):
            try:
                resolved = str(resolver(sym) or "")
                if resolved in ("stock", "etf", "index"):
                    asset_type = resolved
            except Exception as e:
                logger.warning("t_signal daily regime resolve asset %s failed: %s", sym, e)
        if asset_type == "etf":
            try:
                df = repo.get_etf_daily(sym, start, end, columns=["date", "close"])
            except Exception as e:
                logger.warning("t_signal daily regime etf load %s failed: %s", sym, e)
            if (df is None or df.is_empty()) and hasattr(repo, "get_daily_raw"):
                try:
                    df = repo.get_daily_raw(
                        sym, start, end, columns=["date", "close"], asset_type="etf"
                    )
                except Exception as e:
                    logger.warning("t_signal daily regime etf raw load %s failed: %s", sym, e)
        elif asset_type == "index":
            try:
                df = repo.get_index_daily(sym, start, end, columns=["date", "close"])
            except Exception as e:
                logger.warning("t_signal daily regime index load %s failed: %s", sym, e)
        else:
            try:
                df = repo.get_daily(sym, start, end, columns=["date", "close"])
            except Exception as e:
                logger.warning("t_signal daily regime enriched load %s failed: %s", sym, e)
            if (df is None or df.is_empty()) and hasattr(repo, "get_daily_raw"):
                try:
                    df = repo.get_daily_raw(sym, start, end, columns=["date", "close"])
                except Exception as e:
                    logger.warning("t_signal daily regime raw load %s failed: %s", sym, e)
    else:
        try:
            df = repo.get_daily_raw(sym, start, end, columns=["date", "close"])
        except Exception as e:
            logger.warning("t_signal daily regime raw load %s failed: %s", sym, e)

    rows: list[tuple[date, float]] = []
    if df is not None and not df.is_empty() and "date" in df.columns and "close" in df.columns:
        for dval, cval in df.select(["date", "close"]).iter_rows():
            d = _coerce_date(dval)
            try:
                c = float(cval)
            except (TypeError, ValueError):
                continue
            if d is None or d >= as_of_date or c <= 0 or c != c or c == float("inf"):
                continue
            rows.append((d, c))
    rows.sort(key=lambda item: item[0])

    if not rows:
        if cached is not None and cached[1].get("regime") != "unknown":
            return dict(cached[1])
        info = _unknown_daily_regime(sym, as_of_str)
    else:
        last_d = rows[-1][0]
        closes = [c for _, c in rows]
        if _daily_business_days_between(last_d, as_of_date) > DAILY_STALE_BUSINESS_DAYS:
            logger.info(
                "t_signal daily regime skip %s: daily kline stale (last=%s, as_of=%s)",
                sym, last_d, as_of_str,
            )
            info = _unknown_daily_regime(
                sym, as_of_str, bars=len(closes), last_date=last_d.isoformat()
            )
        else:
            info = _classify_daily_regime(sym, as_of_str, closes, last_d)
    with _DAILY_REGIME_LOCK:
        _DAILY_REGIME_CACHE[cache_key] = (now_t, dict(info))
    return info


class SignalEvaluator:
    """从原始 quote 评估各策略候选信号并打分 (0-100, 阈值处=60)。

    打分体系:
      - 触发条件与旧版一致 (阈值可配置), 阈值处的信号 = 60 分;
      - 有分钟 bar (bar_store 注入) 时叠加: 主动买卖流方向分、regime 抑制、
        时段加权、VWAP 阈值波动率自适应;
      - 聚合共振在 TSignalPoller._score_and_gate 完成, evaluate 只产出候选。

    量比计算: 有跨日分钟历史时用真量比 (今日分钟量 ÷ 过去 5 日同时段均量),
    否则回退进程内轮询窗口口径 (每标的最近 N 次成交额), 冷启动跳过。
    """

    WINDOW = 20                  # 量比回退窗口: 最近 20 次拉取的成交额
    RSI_PERIOD = 14              # RSI 计算周期 (按拉取轮次近似, 非固定 bar)
    RANGE_LOOKBACK = 30          # 分时区间突破: 回看最近 30 轮高低点
    FLOW_WINDOW = 5              # 主动买卖流: 近 5 根分钟 bar
    REGIME_BARS = 20             # regime 判定所需最少 bar 数
    SESSION_WARMUP_BARS = 5      # 时段加权生效所需最少 bar 数
    VWAP_ADAPT_BARS = 20         # VWAP 自适应阈值所需最少 bar 数
    OPENING_GUARD_MINUTES = 30   # 开盘前 30 分钟均值回归需短线拐头确认
    OPENING_PULLBACK_PCT = 0.3   # 开盘确认拐头的最小自极值回撤/反弹 (%)
    TURN_CONFIRM_BARS = 5        # 10:00 后拐头确认回看最近 N 根分钟 bar
    TURN_CONFIRM_PCT = 0.3       # 10:00 后拐头确认的最小自区间极值回撤/反弹 (%)

    # 做T策略参数（进程内窗口口径，拉取轮次 ≈ 数秒，窗口仅用于日内相对比较）
    VWAP_REVERT_PCT = 1.5     # 现价偏离当日 VWAP 的基准百分比 (会被波动率自适应放大)
    RSI_OVERSOLD = 25.0       # RSI 低于该值视为超卖
    RSI_OVERBOUGHT = 75.0     # RSI 高于该值视为超买
    RANGE_BREAK_PCT = 0.8     # 突破区间高/低点超过该百分比视为有效突破

    # 日内网格: 以昨收为中枢, 每偏离一档给一次高抛/低吸提示 (档距随波动率放宽)
    GRID_BASE_PCT = 0.8       # 基准档距 (%)
    GRID_ADAPT_BARS = 10      # 波动率自适应所需最少分钟 bar 数
    GRID_MAX_MULT = 2.5       # 自适应档距上限 = 基准 × 该倍数
    # 布林带回归: 近 20 根 1 分钟 bar 收盘价 MA ± kσ (z-score)
    BOLL_PERIOD = 20
    BOLL_K = 2.0
    # 开盘区间突破 (ORB): A股 9:30-10:00 高低点, 10:00 后放量突破区间沿提示
    ORB_START_MINUTE = 9 * 60 + 30
    ORB_END_MINUTE = 10 * 60
    ORB_MIN_BARS = 10         # 开盘区间最少有效分钟 bar 数 (防重启后残缺区间)
    ORB_BUFFER_PCT = 0.1      # 突破幅度阈值 (%)
    # 日内高低点: 现价处于当日振幅两端 10% 区域
    DAY_EXTREME_ZONE = 0.1
    DAY_RANGE_MIN_PCT = 0.8   # 当日振幅低于该百分比视为窄幅横盘, 不提示 (%)
    # 量价背离: 创新高/新低但近 3 分钟均量萎缩至前段的 70% 以下
    DIV_LOOKBACK = 15
    DIV_MIN_BARS = 10
    DIV_RECENT_BARS = 3
    DIV_SHRINK_RATIO = 0.7

    def __init__(
        self,
        bar_store: IntradayKlineStore | None = None,
        daily_repo: Any = None,
    ) -> None:
        self._vol_history: dict[str, deque[float]] = {}
        # 新策略依赖的进程内价格窗口 (每标的最近 N 轮价格)
        self._price_history: dict[str, deque[float]] = {}
        # VWAP 累计: 当日累计成交额/成交量 (由行情字段直接给出, 无需自算)
        # symbol -> 所属交易日 (跨日清零窗口; 2026-12-20 起真正启用)
        self._day_key: dict[str, str] = {}
        # 开盘前 30 分钟已确认拐头的方向集合: symbol -> {"buy","sell"};
        # 一旦确认过拐头, 该方向本时段后续候选不再反复过滤 (避免闸门被 sweep 后重报)
        self._opening_turn: dict[str, set[str]] = {}
        self._vwap_minute: dict[str, int] = {}
        self._bar_store = bar_store
        self.daily_repo = daily_repo

    # ── 跨日清零 ──────────────────────────────────────────────
    def _maybe_reset_day(self, symbol: str, day: str) -> None:
        """交易日变化时清空该标的的进程内窗口, 避免昨日累计量/价格污染今晨指标。

        回归背景: _day_key 曾定义了却从未读写, 价格/量窗口只随进程重启清零,
        次日开盘的量比/RSI/区间全基于脏数据。gate 的跨日复位由调用方传 day 完成。
        """
        if self._day_key.get(symbol) != day:
            self._day_key[symbol] = day
            self._price_history.pop(symbol, None)
            self._vol_history.pop(symbol, None)
            self._opening_turn.pop(symbol, None)

    @staticmethod
    def _day_of(now_ms: int, symbol: str = "") -> str:
        try:
            if symbol and market_of(symbol) == "us":
                dt = datetime.fromtimestamp(now_ms / 1000, tz=US_TZ) - timedelta(hours=4)
                return dt.strftime("%Y-%m-%d")
            return datetime.fromtimestamp(now_ms / 1000, tz=CN_TZ).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return datetime.now().strftime("%Y-%m-%d")

    def reset_runtime(self) -> None:
        """清空全部标的的进程内价格/量窗口 (mock 测试数据清理)。

        分钟 bar 由 IntradayKlineStore.clear_memory 单独清理。
        """
        self._price_history.clear()
        self._vol_history.clear()
        self._day_key.clear()
        self._vwap_minute.clear()
        self._opening_turn.clear()

    def _push_price(self, symbol: str, price: float) -> deque[float]:
        hist = self._price_history.setdefault(symbol, deque(maxlen=max(self.RSI_PERIOD + 1, self.RANGE_LOOKBACK)))
        hist.append(price)
        return hist

    def _push_volume(self, symbol: str, volume: float | None) -> None:
        if volume is None or volume <= 0:
            return
        hist = self._vol_history.setdefault(symbol, deque(maxlen=self.WINDOW))
        hist.append(float(volume))

    def _volume_ratio(self, symbol: str, current: float | None) -> float | None:
        """回退口径: 当前成交额 / 历史窗口均值的比值; 窗口未满返回 None。"""
        if current is None or current <= 0:
            return None
        hist = self._vol_history.get(symbol)
        if hist is None or len(hist) < self.WINDOW:
            return None
        avg = sum(hist) / len(hist)
        if avg <= 0:
            return None
        return current / avg

    # ── 分钟 bar 辅助 (bar_store 缺失时全部静默降级) ──────────
    def _bars(self, symbol: str) -> list[dict[str, Any]]:
        if self._bar_store is None:
            return []
        try:
            return self._bar_store.list_today(symbol)
        except Exception:  # bar store 异常不拖垮评估
            return []

    def _true_volume_ratio(self, symbol: str, now_ms: int) -> float | None:
        """真量比: 今日最新分钟量 ÷ 过去 5 日同时段分钟均量; 历史不足返回 None。"""
        if self._bar_store is None:
            return None
        bars = self._bars(symbol)
        if not bars:
            return None
        last = bars[-1]
        v = last.get("v")
        if v is None or v <= 0:
            return None
        try:
            # 与持久化历史同口径: 本地时区分钟序号 (0-1439)
            dt = vw.local(symbol, int(last["ts_ms"]))
            minute = dt.hour * 60 + dt.minute
            bar_day = dt.strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return None
        try:
            # 历史均量以当前 bar 所属交易日为截止: mock 回放历史日期时
            # 只取回放日之前的持久化分钟量, 不引用未来交易日数据
            avg = self._bar_store.same_minute_vol_avg(
                symbol, minute, days=5, before_date=bar_day
            )
        except Exception:
            avg = None
        if avg is None or avg <= 0:
            return None
        return float(v) / avg

    def _tick_flow(self, symbol: str) -> float | None:
        """主动买卖流 (tick rule 近似): 近 N 根分钟 bar 按 (收-开) 方向给量定符号。

        返回 [-1, 1] 的净流向占比; bar 不足或量缺失返回 None。
        免费快照无逐笔方向, tick rule 是免费数据下最可行的主动买卖流代理。
        """
        bars = [b for b in self._bars(symbol)[-self.FLOW_WINDOW:] if b.get("v") and b.get("c") and b.get("o")]
        if len(bars) < 3:
            return None
        signed = [float(b["v"]) * (1.0 if float(b["c"]) >= float(b["o"]) else -1.0) for b in bars]
        total_abs = sum(abs(s) for s in signed)
        if total_abs <= 0:
            return None
        return sum(signed) / total_abs

    def _regime(self, symbol: str) -> str | None:
        """日内 regime: trend_up / trend_down / range; bar 不足返回 None。

        判定: 近 20 根 bar 收盘斜率 vs 2×平均振幅; 斜率显著 → 趋势日。
        """
        bars = self._bars(symbol)
        if len(bars) < self.REGIME_BARS:
            return None
        w = bars[-self.REGIME_BARS:]
        try:
            closes = [float(b["c"]) for b in w if b.get("c")]
            if len(closes) < self.REGIME_BARS or closes[0] <= 0:
                return None
            slope_pct = (closes[-1] - closes[0]) / closes[0] * 100.0
            rng = [
                (float(b["h"]) - float(b["l"])) / float(b["c"]) * 100.0
                for b in w if b.get("h") and b.get("l") and b.get("c") and float(b["c"]) > 0
            ]
            atr_pct = sum(rng) / len(rng) if rng else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        if atr_pct <= 0:
            return None
        if abs(slope_pct) > max(2.0 * atr_pct, 0.3):
            return "trend_up" if slope_pct > 0 else "trend_down"
        return "range"

    @staticmethod
    def _is_premarket(now_ms: int, symbol: str = "") -> bool:
        """开盘前竞价时段 (9:00-9:30): 不产生盘中信号。"""
        m = _minute_of_day(now_ms, symbol)
        if m is None:
            return False
        return 9 * 60 <= m < 9 * 60 + 30

    @staticmethod
    def _is_opening_guard(now_ms: int, symbol: str = "") -> bool:
        """开盘后 30 分钟内 (A 股/港股 9:30、美股 9:30 ET 开盘): 返回 True。"""
        if symbol and market_of(symbol) == "us":
            try:
                dt = datetime.fromtimestamp(now_ms / 1000, tz=US_TZ)
            except (OSError, OverflowError, ValueError):
                return False
            m = dt.hour * 60 + dt.minute
        else:
            m = _minute_of_day(now_ms, symbol)
            if m is None:
                return False
        open_m = 9 * 60 + 30
        return open_m <= m < open_m + SignalEvaluator.OPENING_GUARD_MINUTES

    def _apply_opening_momentum_guard(
        self,
        symbol: str,
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        """开盘 30 分钟内: 均值回归类信号需见「先顺势走出一段, 再拐头」确认。

        卖: 近窗口内先拉升 ≥ 阈值再自高点回撤 ≥ 阈值 (避免下跌途中接飞刀式卖出);
        买: 近窗口内先下跌 ≥ 阈值再自低点反弹 ≥ 阈值 (避免上涨途中追高式买入)。
        方向一旦确认, 本时段后续同方向候选不再过滤, 避免闸门被 sweep 后重报。
        10:00 后不干预。
        """
        if not signals or not self._is_opening_guard(now_ms):
            return
        hist = list(self._price_history.get(symbol) or ())
        cur_price = hist[-1] if hist else None
        pct = self.OPENING_PULLBACK_PCT / 100.0

        sell_turned = False
        buy_turned = False
        if cur_price is not None and len(hist) >= 2:
            for i, peak in enumerate(hist):
                if peak <= 0:
                    continue
                prior_min = min(hist[: i + 1])
                if prior_min <= peak * (1 - pct) and cur_price <= peak * (1 - pct):
                    sell_turned = True
                    break
            for j, trough in enumerate(hist):
                if trough <= 0:
                    continue
                prior_max = max(hist[: j + 1])
                if prior_max >= trough * (1 + pct) and cur_price >= trough * (1 + pct):
                    buy_turned = True
                    break

        confirmed = self._opening_turn.setdefault(symbol, set())
        if sell_turned:
            confirmed.add("sell")
        if buy_turned:
            confirmed.add("buy")

        kept: list[TSignal] = []
        for s in signals:
            if s.kind not in MEAN_REVERT_KINDS or s.side not in ("buy", "sell"):
                kept.append(s)
                continue
            if s.side in confirmed:
                kept.append(s)
        signals[:] = kept

    def _apply_turn_guard(
        self,
        symbol: str,
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        """开盘 30 分钟后: 均值回归买入需止跌确认, 避免下跌途中持续接飞刀。

        买: 现价已自近 N 根分钟 bar 低点反弹 ≥ 阈值才放行;
        卖侧由网格趋势过滤与开盘拐头确认负责 (上涨途中逆势卖飞);
        量价背离自带缩量衰竭条件, 不额外要求反弹。
        仅在 bar 与评估属同一交易日且数量足够时生效, 冷启动不干预。
        """
        if not signals or self._is_opening_guard(now_ms, symbol):
            return
        bars = self._bars(symbol)
        if len(bars) < 3:
            return
        try:
            bar_day = self._day_of(int(bars[-1].get("ts_ms") or 0), symbol)
        except (TypeError, ValueError, OSError, OverflowError):
            return
        if bar_day != self._day_of(now_ms, symbol):
            return
        recent = bars[-self.TURN_CONFIRM_BARS:]
        lows = [float(b["l"]) for b in recent if b.get("l")]
        if not lows:
            return
        recent_lo = min(lows)
        hist = list(self._price_history.get(symbol) or ())
        cur_price = hist[-1] if hist else None
        if cur_price is None or cur_price <= 0:
            return
        pct = self.TURN_CONFIRM_PCT / 100.0
        ok_buy = recent_lo > 0 and cur_price >= recent_lo * (1 + pct)
        if ok_buy:
            return
        kept: list[TSignal] = []
        for s in signals:
            if (
                s.side == "buy"
                and s.kind in MEAN_REVERT_KINDS
                and s.kind != KIND_VOL_DIVERGENCE
            ):
                continue
            kept.append(s)
        signals[:] = kept

    def _apply_regime_guard(
        self,
        symbol: str,
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        """趋势日对逆势均值回归轻降权 (不依赖 context 开关, 回放链路同样生效)。

        trend_up 降权均值回归类卖出; trend_down 降权买入; 不硬过滤,
        高分极端偏离仍可做T。仅在 bar 与评估属同一交易日时生效。
        """
        if not signals:
            return
        bars = self._bars(symbol)
        if len(bars) < self.REGIME_BARS:
            return
        try:
            bar_day = self._day_of(int(bars[-1].get("ts_ms") or 0), symbol)
        except (TypeError, ValueError, OSError, OverflowError):
            return
        if bar_day != self._day_of(now_ms, symbol):
            return
        regime = self._regime(symbol)
        if regime not in ("trend_up", "trend_down"):
            return
        counter_side = "sell" if regime == "trend_up" else "buy"
        for s in signals:
            if s.kind in MEAN_REVERT_KINDS and s.side == counter_side:
                s.score = round(_clamp(s.score * INTRADAY_COUNTER_PENALTY), 1)

    def _apply_daily_regime_bias(
        self,
        symbol: str,
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        """日线定调偏置 (不依赖 context 开关, mock 回放同样生效)。

        日线单边上涨降权 sell, 单边下跌降权 buy: 普通趋势×0.85, 强趋势×0.7;
        只做方向偏好不硬过滤, 高分逆势机会仍可用于日内做T。
        震荡/数据不足: 不改分, 仅附加提示文案。
        """
        if not signals or self.daily_repo is None:
            return
        info = daily_regime_for_symbol(symbol, self._day_of(now_ms, symbol), self.daily_repo)
        regime = str(info.get("regime") or "unknown")
        hint = str(info.get("summary") or "")
        strength = str(info.get("strength") or "")
        for s in signals:
            s.daily_regime = regime
            s.daily_hint = hint
        if regime == "trend_up":
            counter_side = "sell"
        elif regime == "trend_down":
            counter_side = "buy"
        else:
            return
        penalty = (
            DAILY_STRONG_COUNTER_PENALTY
            if strength == "strong"
            else DAILY_COUNTER_PENALTY
        )
        for s in signals:
            if s.side == counter_side:
                s.score = round(_clamp(s.score * penalty), 1)

    @staticmethod
    def _session_factor(now_ms: int, symbol: str = "") -> float:
        """按标的所属市场的时段权重: 早盘开市 30 分钟内 ×0.8, 尾盘收盘前 30 分钟 ×1.1。

        A 股: 9:31-10:00 / 14:30-15:00; 港股: 9:31-10:00 / 15:30-16:00;
        美股按美东时间 9:31-10:00 / 15:30-16:00。
        """
        try:
            if symbol and market_of(symbol) == "us":
                dt = datetime.fromtimestamp(now_ms / 1000, tz=US_TZ)
            else:
                dt = datetime.fromtimestamp(now_ms / 1000, tz=CN_TZ)
        except (OSError, OverflowError, ValueError):
            return 1.0
        m = dt.hour * 60 + dt.minute
        if market_of(symbol) in ("hk", "us"):
            late_start, close = 15 * 60 + 30, 16 * 60
        else:
            late_start, close = 14 * 60 + 30, 15 * 60
        if 9 * 60 + 31 <= m <= 10 * 60:
            return 0.8
        if late_start <= m <= close:
            return 1.1
        return 1.0

    def _apply_context(
        self,
        symbol: str,
        now_ms: int,
        cfg: dict[str, Any],
        candidates: list[TSignal],
        vwap: float | None,
    ) -> None:
        """候选信号叠加语境分: 主动买卖流 / regime / 时段 (全部需要 bar 预热)。"""
        if not candidates or self._bar_store is None:
            return
        flow = self._tick_flow(symbol)
        regime = self._regime(symbol) if cfg.get("regime_filter", True) else None
        warmup = len(self._bars(symbol)) >= self.SESSION_WARMUP_BARS
        sess = (
            self._session_factor(now_ms, symbol)
            if (warmup and cfg.get("session_weight", True))
            else 1.0
        )

        for s in candidates:
            # 1) 主动买卖流方向分
            if flow is not None and s.side in ("buy", "sell"):
                want = 1.0 if s.side == "buy" else -1.0
                if flow * want > 0.2:
                    s.score = _clamp(s.score + 15.0 * min(abs(flow), 1.0))
                elif flow * want < -0.2:
                    s.score = _clamp(s.score - 10.0 * min(abs(flow), 1.0), lo=5.0)
            # 2) regime 抑制: 趋势日对回归类只轻降权 (保留做T), 震荡日压顺势类
            if regime in ("trend_up", "trend_down") and s.kind in MEAN_REVERT_KINDS:
                s.score = _clamp(s.score * CONTEXT_TREND_REVERT_PENALTY)
            elif regime == "range" and s.kind in TREND_FOLLOW_KINDS:
                s.score = _clamp(s.score * 0.5)
            # 3) 时段加权
            s.score = _clamp(s.score * sess)

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        # 委托模块级实现，保持 self._safe_float 调用兼容
        return _safe_float(value)

    def evaluate(
        self,
        quotes: dict[str, dict[str, Any]],
        cfg: dict[str, Any],
        now_ms: int,
        context: bool = True,
    ) -> list[TSignal]:
        """评估候选信号。

        context: 是否叠加语境修正层 (主动买卖流/regime/时段)。mock 测试链路
        传 False——合成行情下这些层只有噪声抑制效果, 会让测试页看不到信号。
        """
        signals: list[TSignal] = []
        for symbol, raw in quotes.items():
            if self._is_premarket(now_ms, symbol):
                continue
            # 单标的覆盖优先于全局: 阈值/策略/语境开关均按标的各自解析
            scfg = resolve_symbol_config(cfg, symbol)
            price_th = float(scfg["price_change_pct_threshold"])
            vol_th = float(scfg["volume_ratio_threshold"])
            imb_th = float(scfg["big_order_imbalance_threshold"])
            raw_strategies = scfg.get("strategies")
            # 显式空列表 = 该标的全部策略关闭 (不回退到全量); 缺失才用全量兜底
            strategies = set(STRATEGY_KINDS) if raw_strategies is None else set(raw_strategies)
            name = str(raw.get("name") or symbol)
            # 每个标的独立过守卫/语境/日线定调, 避免后评估标的的状态误伤前一个标的
            sym_signals: list[TSignal] = []

            # 按市场分流: A 股/港股/美股共用价格与分钟 bar 策略; 港美股跳过盘口与量比
            if is_a_stock(symbol):
                self._evaluate_a_stock(
                    symbol, raw, name, price_th, vol_th, imb_th, strategies, now_ms, sym_signals,
                    cfg=scfg, context=context,
                )
            elif is_hk_stock(symbol) or is_us_stock(symbol):
                self._evaluate_hk(
                    symbol, raw, name, price_th, strategies, now_ms, sym_signals,
                    cfg=scfg, context=context,
                )
            else:
                continue
            minute = now_ms // vw.MINUTE
            if (strategies.intersection(vw.KINDS) and self._vwap_minute.get(symbol) != minute
                    and vw.slot(symbol, now_ms) is not None):
                self._vwap_minute[symbol] = minute
                bars = [b for b in self._bars(symbol) if b["ts_ms"] // vw.MINUTE < minute]
                window = list(vw.points(symbol, bars))
                cur = _safe_float(raw.get("now") or raw.get("price"))
                prev = _safe_float(raw.get("close"))
                managed = scfg.get("managed_vwap", True)
                decision = vw.decide(window, market_of(symbol), legacy=not managed)
                if managed and vw.slot(symbol, now_ms) >= session_end(symbol, now_ms) - 10:
                    decision = None
                if (decision and decision.kind in strategies and cur and cur > 0 and prev and prev > 0
                        and vw.target_minute(symbol, window[-1].ts, 1) == minute):
                    sym_signals.append(TSignal(
                        kind=decision.kind, symbol=symbol, name=name, ts_ms=now_ms,
                        price=cur, prev_close=prev, change_pct=(cur / prev - 1) * 100,
                        detail=(f"{KIND_LABELS[decision.kind]} · 分钟均价 {window[-1].vwap:.3f} "
                                f"Z {decision.z:.2f} ER {decision.er:.2f} 量比 {decision.rvol:.2f}"
                                + "".join(f" · {tag}" for tag in decision.evidence)),
                        phase="open" if managed else "",
                        side=decision.side, severity="medium", score=75 + 5 * len(decision.evidence),
                    ))
            signals.extend(sym_signals)

        return signals

    def _evaluate_a_stock(
        self,
        symbol: str,
        raw: dict[str, Any],
        name: str,
        price_th: float,
        vol_th: float,
        imb_th: float,
        strategies: set[str],
        now_ms: int,
        signals: list[TSignal],
        cfg: dict[str, Any] | None = None,
        context: bool = True,
    ) -> None:
        self._maybe_reset_day(symbol, self._day_of(now_ms, symbol))
        now_price = self._safe_float(raw.get("now"))
        # 昨收: 统一行情 schema 键为 prev_close, 旧 easyquotation 口径为 close, 两者兼容
        prev_close = self._safe_float(
            raw.get("prev_close") if raw.get("prev_close") is not None else raw.get("close")
        )
        volume = self._safe_float(raw.get("volume"))
        bid1_v = self._safe_float(raw.get("bid1_volume"))
        ask1_v = self._safe_float(raw.get("ask1_volume"))

        if now_price is None or prev_close is None or prev_close <= 0:
            return

        change_pct = (now_price - prev_close) / prev_close * 100.0

        # ── 1. 涨跌幅阈值 ──
        if KIND_PRICE in strategies and abs(change_pct) >= price_th:
            direction = "上涨" if change_pct > 0 else "下跌"
            signals.append(TSignal(
                kind=KIND_PRICE,
                symbol=symbol,
                name=name,
                ts_ms=now_ms,
                price=now_price,
                prev_close=prev_close,
                change_pct=change_pct,
                detail=f"现价 {now_price:.2f} ({direction} {abs(change_pct):.2f}%, 阈值 ±{price_th:.1f}%)",
                severity=KIND_SEVERITY[KIND_PRICE],
                side="sell" if change_pct > 0 else "buy",  # 冲高 T 卖 / 超跌 T 买
                score=_clamp(abs(change_pct) / price_th * 60.0),
            ))

        # ── 2. 量比异动 (真量比优先, 无历史回退轮询窗口) ──
        self._push_volume(symbol, volume)
        ratio = self._true_volume_ratio(symbol, now_ms)
        if ratio is not None:
            ratio_label = "真量比"
            ratio_note = "今日分钟量 ÷ 近 5 日同时段均量"
        else:
            ratio = self._volume_ratio(symbol, volume)
            ratio_label = "即时量比"
            ratio_note = f"窗口 {self.WINDOW} 轮均值"
        if KIND_VOLUME in strategies and ratio is not None and ratio >= vol_th:
            signals.append(TSignal(
                kind=KIND_VOLUME,
                symbol=symbol,
                name=name,
                ts_ms=now_ms,
                price=now_price,
                prev_close=prev_close,
                change_pct=change_pct,
                detail=(
                    f"成交额 {volume / 10000:.1f}万, {ratio_label} {ratio:.1f}x "
                    f"({ratio_note}, 阈值 {vol_th:.1f}x)"
                ),
                severity=KIND_SEVERITY[KIND_VOLUME],
                score=_clamp(ratio / vol_th * 60.0),
            ))

        # ── 3. 买卖盘失衡 ──
        if KIND_BIG_ORDER in strategies and bid1_v is not None and ask1_v is not None and max(bid1_v, ask1_v) > 0:
            imbalance = abs(bid1_v - ask1_v) / max(bid1_v, ask1_v)
            if imbalance >= imb_th:
                if bid1_v > ask1_v:
                    side = "买盘强势"
                    side_label = "买入"
                else:
                    side = "卖盘强势"
                    side_label = "卖出"
                signals.append(TSignal(
                    kind=KIND_BIG_ORDER,
                    symbol=symbol,
                    name=name,
                    ts_ms=now_ms,
                    price=now_price,
                    prev_close=prev_close,
                    change_pct=change_pct,
                    detail=(
                        f"{side} (买一 {bid1_v:g} 手 vs 卖一 {ask1_v:g} 手, "
                        f"失衡度 {imbalance:.0%}, 阈值 {imb_th:.0%}) — 倾向: {side_label}"
                    ),
                    severity=KIND_SEVERITY[KIND_BIG_ORDER],
                    side="buy" if bid1_v > ask1_v else "sell",
                    score=_clamp(imbalance / imb_th * 60.0),
                ))

        # ── 4-6. VWAP均价回归 / RSI极值反转 / 分时区间突破 ──
        self._evaluate_t_strategies(
            symbol, raw, name, now_price, prev_close, change_pct, strategies, now_ms, signals
        )

        # ── 7-11. 日内网格 / 布林带回归 / 开盘区间突破 / 日内高低点 / 量价背离 ──
        self._evaluate_extra_strategies(
            symbol, raw, name, now_price, prev_close, change_pct, strategies, now_ms, signals
        )

        # ── 开盘 30 分钟: 均值回归需短线拐头确认, 避免单边途中逆势低卖/高买 ──
        self._apply_opening_momentum_guard(symbol, now_ms, signals)
        self._apply_turn_guard(symbol, now_ms, signals)
        # 趋势日只做顺势回踩: 单边上涨不卖、单边下跌不买 (逆势均值回归类过滤)
        self._apply_regime_guard(symbol, now_ms, signals)

        # ── 语境叠加: 主动买卖流 / regime / 时段 (需要 bar 预热) ──
        # context=False (mock 测试链路) 时跳过: regime/时段/买卖流都是为真实
        # 微观结构设计的修正层, 对合成随机游走只有噪声抑制效果, 会让测试页
        # 几乎永远看不到信号 (阈值处 60 分被 ×0.5/×0.8 压到线下)。
        if context:
            vwap = self._current_vwap(raw)
            self._apply_context(symbol, now_ms, {
                # 尊重用户配置开关 (此前硬编码 True, 配置页开关无效)
                "regime_filter": bool((cfg or {}).get("regime_filter", True)),
                "session_weight": bool((cfg or {}).get("session_weight", True)),
            }, signals, vwap)
        self._apply_daily_regime_bias(symbol, now_ms, signals)

    @staticmethod
    def _us_volume_stale(symbol: str, now_ms: int) -> bool:
        """美股当前是否处于「免费源不更新累计量额」的时段(盘前/夜盘)。"""
        if market_of(symbol) != "us":
            return False
        try:
            dt = datetime.fromtimestamp(now_ms / 1000, tz=US_TZ)
        except (OSError, OverflowError, ValueError):
            return False
        m = dt.hour * 60 + dt.minute
        return m < 570 or m >= 1200

    def _current_vwap(self, raw: dict[str, Any]) -> float | None:
        """当日累计成交额 / 累计成交量(股); 口径异常返回 None。"""
        amount = self._safe_float(raw.get("amount"))
        vol = self._safe_float(raw.get("volume"))
        if amount is None or vol is None or vol <= 0:
            return None
        # volume 口径为"手"（100 股/手，三源 normalizer 已统一），amount 为"元"
        vwap = amount / (vol * 100.0)
        return vwap if vwap > 0 else None

    def _evaluate_t_strategies(
        self,
        symbol: str,
        raw: dict[str, Any],
        name: str,
        now_price: float,
        prev_close: float,
        change_pct: float,
        strategies: set[str],
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        hist = self._push_price(symbol, now_price)

        # ── 4. VWAP 均价回归 ──
        # 当日累计成交额/累计成交量 = 均价 (免费源 amount/volume 为当日累计, 直接可得)。
        # 价格大幅偏离均价后向均价回归是日内做T的经典高胜率形态:
        #   正偏离过大 → 冲高回落倾向 (卖出/做T卖点半径), 负偏离过大 → 超跌反弹倾向 (买入)。
        if KIND_VWAP_REVERT in strategies:
            vwap = self._current_vwap(raw)
            if vwap is not None and now_price * 0.5 <= vwap <= now_price * 1.5:
                dev_pct = (now_price - vwap) / vwap * 100.0
                # 波动率自适应阈值: 高波动票用固定 1.5% 会天天触发, 用近 30 bar
                # 偏离标准差放大基准 (低波动票保持基准, 不会永远够不着)。
                vwap_th = self.VWAP_REVERT_PCT
                bars = self._bars(symbol)
                if len(bars) >= self.VWAP_ADAPT_BARS:
                    try:
                        devs = [
                            (float(b["c"]) - vwap) / vwap * 100.0
                            for b in bars[-30:] if b.get("c")
                        ]
                        if len(devs) >= self.VWAP_ADAPT_BARS and vwap > 0:
                            mean_d = sum(devs) / len(devs)
                            std_d = (sum((d - mean_d) ** 2 for d in devs) / len(devs)) ** 0.5
                            # 封顶 2.5× 基准: 自适应阈值只放宽不失控,
                            # 极端深跌 (如尾盘急杀 -4%+) 始终能触发, 不漏大机会
                            vwap_th = max(vwap_th, min(round(1.5 * std_d, 2), vwap_th * 2.5))
                    except (TypeError, ValueError, ZeroDivisionError):
                        pass
                if abs(dev_pct) >= vwap_th:
                    tendency = "卖出" if dev_pct > 0 else "买入"
                    signals.append(TSignal(
                        kind=KIND_VWAP_REVERT,
                        symbol=symbol,
                        name=name,
                        ts_ms=now_ms,
                        price=now_price,
                        prev_close=prev_close,
                        change_pct=change_pct,
                        detail=(
                            f"现价 {now_price:.2f} 偏离当日均价 {vwap:.2f} 达 {dev_pct:+.2f}% "
                            f"(自适应阈值 ±{vwap_th:.2f}%) — 倾向: {tendency}"
                        ),
                        severity=KIND_SEVERITY[KIND_VWAP_REVERT],
                        side="sell" if dev_pct > 0 else "buy",
                        score=_clamp(abs(dev_pct) / vwap_th * 60.0),
                        # 每再深一个阈值宽度 → 闸门升级重报一次:
                        # 持续深跌不再是"只报第一条", 分批建仓每档都有提示
                        gate_level=max(1, int(abs(dev_pct) / vwap_th)),
                    ))

        bars = self._bars(symbol)

        # ── 5. RSI 极值反转 ──
        # 优先用 1 分钟 bar 收盘序列 (真实分钟级); bar 不足时回退轮次报价近似。
        # 极值反转在震荡市做T胜率较高: 超卖 → 买入倾向, 超买 → 卖出倾向。
        if KIND_RSI_EXTREME in strategies:
            rsi: float | None = None
            rsi_basis = ""
            if len(bars) >= self.RSI_PERIOD + 1:
                closes = [float(b["c"]) for b in bars[-(self.RSI_PERIOD + 1):] if b.get("c")]
                if len(closes) == self.RSI_PERIOD + 1:
                    rsi = self._rsi(closes)
                    rsi_basis = "1分钟bar"
            if rsi is None and len(hist) >= self.RSI_PERIOD + 1:
                rsi = self._rsi(list(hist))
                rsi_basis = "轮次报价"
            if rsi is not None and (rsi <= self.RSI_OVERSOLD or rsi >= self.RSI_OVERBOUGHT):
                tendency = "买入" if rsi <= self.RSI_OVERSOLD else "卖出"
                state = "超卖" if rsi <= self.RSI_OVERSOLD else "超买"
                # 阈值处 = 60 分, 越极端分越高 (每偏离 1 点 +3)
                overshoot = (self.RSI_OVERSOLD - rsi) if rsi <= self.RSI_OVERSOLD else (rsi - self.RSI_OVERBOUGHT)
                signals.append(TSignal(
                    kind=KIND_RSI_EXTREME,
                    symbol=symbol,
                    name=name,
                    ts_ms=now_ms,
                    price=now_price,
                    prev_close=prev_close,
                    change_pct=change_pct,
                    detail=(
                        f"短周期 RSI({self.RSI_PERIOD}, {rsi_basis}) = {rsi:.1f} ({state}, "
                        f"阈值 {self.RSI_OVERSOLD:.0f}/{self.RSI_OVERBOUGHT:.0f}) — 倾向: {tendency}"
                    ),
                    severity=KIND_SEVERITY[KIND_RSI_EXTREME],
                    side="buy" if rsi <= self.RSI_OVERSOLD else "sell",
                    score=_clamp(60.0 + overshoot * 3.0),
                    # RSI 每再极端 5 点 → 升级重报 (持续超卖分批买的提示节奏)
                    gate_level=max(1, int(overshoot / 5.0)),
                ))

        # ── 6. 分时区间突破 ──
        # 优先用近 N 根 1 分钟 bar 的高低点构成区间, bar 不足回退轮次报价窗口。
        # 现价放量突破区间沿: 突破上沿 → 顺势买入倾向; 跌破下沿 → 顺势卖出倾向。
        if KIND_RANGE_BREAK in strategies:
            hi: float | None = None
            lo: float | None = None
            basis = f"近 {self.RANGE_LOOKBACK} 轮"
            if len(bars) >= self.RANGE_LOOKBACK + 1:
                wb = bars[-(self.RANGE_LOOKBACK + 1):-1]
                hs = [float(b["h"]) for b in wb if b.get("h")]
                ls = [float(b["l"]) for b in wb if b.get("l")]
                if len(hs) == self.RANGE_LOOKBACK and len(ls) == self.RANGE_LOOKBACK:
                    hi, lo = max(hs), min(ls)
                    basis = f"近 {self.RANGE_LOOKBACK} 分钟"
            elif len(hist) >= self.RANGE_LOOKBACK:
                window = list(hist)[:-1]  # 排除当前价, 用前 N 轮构成区间
                hi, lo = max(window), min(window)
            if hi is not None and lo is not None and hi > lo:
                if now_price >= hi * (1 + self.RANGE_BREAK_PCT / 100.0):
                    signals.append(TSignal(
                        kind=KIND_RANGE_BREAK,
                        symbol=symbol,
                        name=name,
                        ts_ms=now_ms,
                        price=now_price,
                        prev_close=prev_close,
                        change_pct=change_pct,
                        detail=(
                            f"突破{basis}区间上沿 {hi:.2f} "
                            f"(现价 {now_price:.2f}, 阈值 +{self.RANGE_BREAK_PCT:.1f}%) — 倾向: 买入"
                        ),
                        severity=KIND_SEVERITY[KIND_RANGE_BREAK],
                        side="buy",
                        score=_clamp(
                            (now_price - hi) / hi * 100.0 / self.RANGE_BREAK_PCT * 60.0
                        ),
                    ))
                elif now_price <= lo * (1 - self.RANGE_BREAK_PCT / 100.0):
                    signals.append(TSignal(
                        kind=KIND_RANGE_BREAK,
                        symbol=symbol,
                        name=name,
                        ts_ms=now_ms,
                        price=now_price,
                        prev_close=prev_close,
                        change_pct=change_pct,
                        detail=(
                            f"跌破{basis}区间下沿 {lo:.2f} "
                            f"(现价 {now_price:.2f}, 阈值 -{self.RANGE_BREAK_PCT:.1f}%) — 倾向: 卖出"
                        ),
                        severity=KIND_SEVERITY[KIND_RANGE_BREAK],
                        side="sell",
                        score=_clamp(
                            (lo - now_price) / lo * 100.0 / self.RANGE_BREAK_PCT * 60.0
                        ),
                    ))

    def _evaluate_extra_strategies(
        self,
        symbol: str,
        raw: dict[str, Any],
        name: str,
        now_price: float,
        prev_close: float,
        change_pct: float,
        strategies: set[str],
        now_ms: int,
        signals: list[TSignal],
    ) -> None:
        """日内网格 / 布林带回归 / 开盘区间突破 / 日内高低点 / 量价背离。"""
        bars: list[dict[str, Any]] | None = None
        cur_min = _minute_of_day(now_ms, symbol)

        def _bars_once() -> list[dict[str, Any]]:
            nonlocal bars
            if bars is None:
                bars = self._bars(symbol)
            return bars

        # ── 7. 日内网格 ──
        # 中轴优先用当日 VWAP (趋势日昨收会长期偏离), 无成交额时回退昨收;
        # 每偏离一档给一次高抛/低吸提示; 档距随近 20 根 bar 平均振幅自适应放宽。
        # 趋势日禁止逆势网格: 单边上涨不卖、单边下跌不买, 避免一路卖飞/接飞刀。
        if KIND_GRID in strategies and prev_close > 0:
            step_pct = self.GRID_BASE_PCT
            gbars = _bars_once()
            if len(gbars) >= self.GRID_ADAPT_BARS:
                rng = []
                for b in gbars[-20:]:
                    h = _safe_float(b.get("h"))
                    lo = _safe_float(b.get("l"))
                    c = _safe_float(b.get("c"))
                    if h is not None and lo is not None and c is not None and c > 0:
                        rng.append((h - lo) / c * 100.0)
                if len(rng) >= self.GRID_ADAPT_BARS:
                    avg_rng = sum(rng) / len(rng)
                    step_pct = max(
                        step_pct,
                        min(round(avg_rng, 2), step_pct * self.GRID_MAX_MULT),
                    )
            vwap = self._current_vwap(raw)
            center = vwap if (vwap is not None and now_price * 0.5 <= vwap <= now_price * 1.5) else prev_close
            center_label = "当日均价" if center == vwap and vwap is not None else "网格中枢"
            dev_pct = (now_price - center) / center * 100.0
            regime = self._regime(symbol)
            # 网格只在震荡/无趋势时生效, 单边趋势日不做高抛低吸
            blocked_trend = regime in ("trend_up", "trend_down")
            if step_pct > 0 and abs(dev_pct) >= step_pct and not blocked_trend:
                level = max(1, int(abs(dev_pct) / step_pct))
                tendency = "卖出 (高抛)" if dev_pct > 0 else "买入 (低吸)"
                signals.append(TSignal(
                    kind=KIND_GRID,
                    symbol=symbol,
                    name=name,
                    ts_ms=now_ms,
                    price=now_price,
                    prev_close=prev_close,
                    change_pct=change_pct,
                    detail=(
                        f"现价 {now_price:.2f} 偏离{center_label} {center:.2f} {dev_pct:+.2f}% "
                        f"(第 {level} 档, 档距 {step_pct:.2f}%) — 倾向: {tendency}"
                    ),
                    severity=KIND_SEVERITY[KIND_GRID],
                    side="sell" if dev_pct > 0 else "buy",
                    score=_clamp(abs(dev_pct) / step_pct * 60.0),
                    gate_level=level,
                ))

        # ── 8. 布林带回归 ──
        # 近 20 根 1 分钟 bar 收盘价 MA ± 2σ; 现价触及外轨视为短期过度延伸,
        # 与 VWAP (当日累计均价) 视角互补, 共振时分数叠加。
        if KIND_BOLL_REVERT in strategies:
            bbars = _bars_once()
            if len(bbars) >= self.BOLL_PERIOD:
                closes = [float(b["c"]) for b in bbars[-self.BOLL_PERIOD:] if b.get("c")]
                if len(closes) == self.BOLL_PERIOD:
                    mean = sum(closes) / self.BOLL_PERIOD
                    var = sum((c - mean) ** 2 for c in closes) / self.BOLL_PERIOD
                    std = var ** 0.5
                    if std > 0:
                        z = (now_price - mean) / std
                        if abs(z) >= self.BOLL_K:
                            tendency = "卖出" if z > 0 else "买入"
                            signals.append(TSignal(
                                kind=KIND_BOLL_REVERT,
                                symbol=symbol,
                                name=name,
                                ts_ms=now_ms,
                                price=now_price,
                                prev_close=prev_close,
                                change_pct=change_pct,
                                detail=(
                                    f"现价 {now_price:.2f} 偏离布林中轨 {mean:.2f} {z:+.1f}σ "
                                    f"(MA{self.BOLL_PERIOD} ± {self.BOLL_K:.0f}σ, z 阈值 ±{self.BOLL_K:.1f}) "
                                    f"— 倾向: {tendency}"
                                ),
                                severity=KIND_SEVERITY[KIND_BOLL_REVERT],
                                side="sell" if z > 0 else "buy",
                                score=_clamp(abs(z) / self.BOLL_K * 60.0),
                                gate_level=max(1, int(abs(z) / self.BOLL_K)),
                            ))

        # ── 9. 开盘区间突破 (ORB) ──
        # 9:30-10:00 的高低点为当日多空分界, 10:00 后突破区间沿顺势提示。
        if KIND_ORB in strategies and cur_min is not None and cur_min >= self.ORB_END_MINUTE:
            orb_bars = []
            for b in _bars_once():
                m = _minute_of_day(int(b.get("ts_ms") or 0), symbol)
                if m is not None and self.ORB_START_MINUTE <= m < self.ORB_END_MINUTE:
                    orb_bars.append(b)
            if len(orb_bars) >= self.ORB_MIN_BARS:
                hs = [float(b["h"]) for b in orb_bars if b.get("h")]
                ls = [float(b["l"]) for b in orb_bars if b.get("l")]
                if hs and ls:
                    or_hi, or_lo = max(hs), min(ls)
                    buf = self.ORB_BUFFER_PCT
                    if or_hi > 0 and now_price >= or_hi * (1 + buf / 100.0):
                        excess = (now_price / or_hi - 1.0) * 100.0
                        signals.append(TSignal(
                            kind=KIND_ORB,
                            symbol=symbol,
                            name=name,
                            ts_ms=now_ms,
                            price=now_price,
                            prev_close=prev_close,
                            change_pct=change_pct,
                            detail=(
                                f"突破开盘 30 分钟区间上沿 {or_hi:.2f} "
                                f"(现价 {now_price:.2f}, 超出 {excess:.2f}%, 阈值 +{buf:.2f}%) — 倾向: 买入"
                            ),
                            severity=KIND_SEVERITY[KIND_ORB],
                            side="buy",
                            score=_clamp(excess / buf * 60.0),
                            gate_level=max(1, int(excess / buf)),
                        ))
                    elif or_lo > 0 and now_price <= or_lo * (1 - buf / 100.0):
                        excess = (1.0 - now_price / or_lo) * 100.0
                        signals.append(TSignal(
                            kind=KIND_ORB,
                            symbol=symbol,
                            name=name,
                            ts_ms=now_ms,
                            price=now_price,
                            prev_close=prev_close,
                            change_pct=change_pct,
                            detail=(
                                f"跌破开盘 30 分钟区间下沿 {or_lo:.2f} "
                                f"(现价 {now_price:.2f}, 超出 {excess:.2f}%, 阈值 -{buf:.2f}%) — 倾向: 卖出"
                            ),
                            severity=KIND_SEVERITY[KIND_ORB],
                            side="sell",
                            score=_clamp(excess / buf * 60.0),
                            gate_level=max(1, int(excess / buf)),
                        ))

        # ── 10. 日内高低点 (区间位置) ──
        # 现价落入当日振幅上下 10% 区域: 下沿低吸 / 上沿高抛。振幅过窄的横盘不提示。
        if KIND_DAY_EXTREME in strategies and prev_close > 0:
            day_high = _safe_float(raw.get("high"))
            day_low = _safe_float(raw.get("low"))
            if day_high is not None and day_low is not None and day_high > day_low:
                range_pct = (day_high - day_low) / prev_close * 100.0
                if range_pct >= self.DAY_RANGE_MIN_PCT:
                    pos = (now_price - day_low) / (day_high - day_low)
                    pos = max(0.0, min(1.0, pos))
                    side = ""
                    closeness = 0.0
                    if pos <= self.DAY_EXTREME_ZONE:
                        side = "buy"
                        closeness = 1.0 - pos / self.DAY_EXTREME_ZONE
                        edge, tendency = "下沿", "买入 (低吸)"
                    elif pos >= 1.0 - self.DAY_EXTREME_ZONE:
                        side = "sell"
                        closeness = (pos - (1.0 - self.DAY_EXTREME_ZONE)) / self.DAY_EXTREME_ZONE
                        edge, tendency = "上沿", "卖出 (高抛)"
                    if side:
                        signals.append(TSignal(
                            kind=KIND_DAY_EXTREME,
                            symbol=symbol,
                            name=name,
                            ts_ms=now_ms,
                            price=now_price,
                            prev_close=prev_close,
                            change_pct=change_pct,
                            detail=(
                                f"现价 {now_price:.2f} 处于日内区间 {day_low:.2f}-{day_high:.2f} "
                                f"{edge} (位置 {pos:.0%}, 振幅 {range_pct:.2f}%) — 倾向: {tendency}"
                            ),
                            severity=KIND_SEVERITY[KIND_DAY_EXTREME],
                            side=side,
                            score=_clamp(60.0 + closeness * 20.0),
                        ))

        # ── 11. 量价背离 ──
        # 创新高/新低但近 3 分钟均量萎缩至前段 70% 以下: 上攻乏力 → 卖, 抛压衰竭 → 买。
        # 只用已完成分钟 bar (排除当前未走完的分钟, 其分钟量是渐进值会虚低)。
        if KIND_VOL_DIVERGENCE in strategies:
            completed = []
            for b in _bars_once():
                v = _safe_float(b.get("v"))
                if v is None or v <= 0:
                    continue
                m = _minute_of_day(int(b.get("ts_ms") or 0), symbol)
                if cur_min is not None and m == cur_min:
                    continue
                completed.append(b)
            window = completed[-self.DIV_LOOKBACK:]
            if len(window) >= self.DIV_MIN_BARS:
                closes = [float(b["c"]) for b in window if b.get("c")]
                if len(closes) >= self.DIV_MIN_BARS:
                    recent = window[-self.DIV_RECENT_BARS:]
                    earlier = window[:-self.DIV_RECENT_BARS]
                    recent_avg = sum(float(b["v"]) for b in recent) / len(recent)
                    earlier_avg = sum(float(b["v"]) for b in earlier) / len(earlier)
                    if earlier_avg > 0:
                        ratio = recent_avg / earlier_avg
                        if ratio <= self.DIV_SHRINK_RATIO:
                            w_hi, w_lo = max(closes), min(closes)
                            side = ""
                            if now_price > w_hi and w_hi > w_lo:
                                side, tendency, edge = "sell", "卖出", "顶背离"
                            elif now_price < w_lo and w_hi > w_lo:
                                side, tendency, edge = "buy", "买入", "底背离"
                            if side:
                                signals.append(TSignal(
                                    kind=KIND_VOL_DIVERGENCE,
                                    symbol=symbol,
                                    name=name,
                                    ts_ms=now_ms,
                                    price=now_price,
                                    prev_close=prev_close,
                                    change_pct=change_pct,
                                    detail=(
                                        f"量价{edge}: 现价 {now_price:.2f} 创近 {len(window)} 分钟"
                                        f"{'新高' if side == 'sell' else '新低'}, "
                                        f"近 {len(recent)} 分钟均量仅为前段 {ratio:.0%} "
                                        f"(缩量阈值 {self.DIV_SHRINK_RATIO:.0%}) — 倾向: {tendency}"
                                    ),
                                    severity=KIND_SEVERITY[KIND_VOL_DIVERGENCE],
                                    side=side,
                                    score=_clamp(
                                        60.0 + (self.DIV_SHRINK_RATIO - ratio) / self.DIV_SHRINK_RATIO * 40.0
                                    ),
                                ))

    @classmethod
    def _rsi(cls, prices: list[float]) -> float | None:
        """Wilder 平滑近似: 用窗口内涨跌幅均值比计算短周期 RSI。"""
        diffs = [b - a for a, b in pairwise(prices)]
        gains = sum(d for d in diffs if d > 0)
        losses = -sum(d for d in diffs if d < 0)
        total = gains + losses
        if total <= 0:
            return None
        return gains / total * 100.0

    def _evaluate_hk(
        self,
        symbol: str,
        raw: dict[str, Any],
        name: str,
        price_th: float,
        strategies: set[str],
        now_ms: int,
        signals: list[TSignal],
        cfg: dict[str, Any] | None = None,
        context: bool = True,
    ) -> None:
        """港股/美股评估: 涨跌幅 + 价格/分钟 bar 类策略 (与 A 股共用实现)。

        字段: price / lastPrice (腾讯 hkquote; 均为字符串), 兼容统一行情
        schema 的 now / prev_close (mock 与调度器标准化链路使用这套键)。
        无 bid/ask: 盘口失衡跳过; 量比口径不适用港美股 (amount 跨日波动剧烈) 跳过。
        """
        self._maybe_reset_day(symbol, self._day_of(now_ms, symbol))
        price = self._safe_float(raw.get("price"))
        if price is None:
            price = self._safe_float(raw.get("now"))
        prev_close = self._safe_float(raw.get("lastPrice"))
        if prev_close is None:
            prev_close = self._safe_float(
                raw.get("prev_close") if raw.get("prev_close") is not None else raw.get("close")
            )
        if price is None or prev_close is None or prev_close <= 0:
            return

        change_pct = (price - prev_close) / prev_close * 100.0
        norm = dict(raw)
        norm["now"] = price
        norm["prev_close"] = prev_close
        # 美股盘前(04:00-09:30 ET)/夜盘(20:00-04:00 ET)：新浪等免费源只更新扩展时段价格，
        # volume/amount 仍是上一交易日累计值（不随盘前成交变化）。若直接当当日 VWAP，
        # 会长期偏离（如昨 VWAP 137.8 vs 盘前 139~141），VWAP 回归/网格全部单向出 S。
        if self._us_volume_stale(symbol, now_ms):
            norm["volume"] = None
            norm["amount"] = None

        if KIND_PRICE in strategies and abs(change_pct) >= price_th:
            direction = "上涨" if change_pct > 0 else "下跌"
            signals.append(TSignal(
                kind=KIND_PRICE,
                symbol=symbol,
                name=name,
                ts_ms=now_ms,
                price=price,
                prev_close=prev_close,
                change_pct=change_pct,
                detail=f"现价 {price:.2f} ({direction} {abs(change_pct):.2f}%, 阈值 ±{price_th:.1f}%)",
                severity=KIND_SEVERITY[KIND_PRICE],
                side="sell" if change_pct > 0 else "buy",
                score=_clamp(abs(change_pct) / price_th * 60.0),
            ))

        self._evaluate_t_strategies(
            symbol, norm, name, price, prev_close, change_pct, strategies, now_ms, signals
        )
        self._evaluate_extra_strategies(
            symbol, norm, name, price, prev_close, change_pct, strategies, now_ms, signals
        )
        self._apply_opening_momentum_guard(symbol, now_ms, signals)
        self._apply_turn_guard(symbol, now_ms, signals)
        self._apply_regime_guard(symbol, now_ms, signals)
        if context:
            self._apply_context(symbol, now_ms, {
                "regime_filter": bool((cfg or {}).get("regime_filter", True)),
                "session_weight": bool((cfg or {}).get("session_weight", True)),
            }, signals, self._current_vwap(norm))
        self._apply_daily_regime_bias(symbol, now_ms, signals)


# ================================================================
# Cooldown 去重 + 历史落盘
# ================================================================

class CooldownTracker:
    """(symbol, kind) 维度 cooldown, 内存级, 进程重启即清空。"""

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()

    def allow(self, symbol: str, kind: str, cooldown_sec: int) -> bool:
        if cooldown_sec <= 0:
            return True
        key = (symbol, kind)
        now = time.time()
        with self._lock:
            last = self._last.get(key, 0.0)
            if now - last < cooldown_sec:
                return False
            self._last[key] = now
            return True


class SignalStore:
    """进程内最近 N 条信号 + JSONL 落盘 (供 /recent 端点读取)。"""

    def __init__(self, data_dir: Path, max_records: int = 200) -> None:
        self._lock = threading.Lock()
        self._max = max_records
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_records)
        self._path = data_dir / "user_data" / "t_signals.jsonl"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._write_count = 0

    def append(self, signal: TSignal) -> None:
        rec = signal.to_dict()
        with self._lock:
            self._recent.append(rec)
            try:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError as e:
                logger.warning("t_signal.jsonl write failed: %s", e)
            self._write_count += 1
            if self._write_count >= 50:
                self._write_count = 0
                self._prune_locked()

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """返回最近 limit 条, 时间倒序。

        进程内存 deque 在服务重启后清空，而 JSONL 落盘文件仍在；
        内存条数不足 limit 时从 JSONL 尾部补齐，避免重启后页面看不到
        近期信号（飞书推送仍在发，但列表为空的割裂体验）。
        磁盘补齐的读取在锁外执行 (append 只做行级追加, 偶发读到半行
        会被 JSON 解析容错跳过), 不再阻塞 poller 线程的 append。
        """
        with self._lock:
            items = list(self._recent)
        need = max(0, limit - len(items))
        disk_tail: list[dict[str, Any]] = []
        if need > 0:
            try:
                lines = self._path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            seen = {(r.get("ts_ms"), r.get("symbol"), r.get("kind")) for r in items}
            for ln in reversed(lines):
                if need <= 0:
                    break
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                key = (rec.get("ts_ms"), rec.get("symbol"), rec.get("kind"))
                if key in seen:
                    continue
                seen.add(key)
                disk_tail.append(rec)
                need -= 1
        items.reverse()          # 内存段（旧→新）
        disk_tail.reverse()      # 磁盘段（旧→新）
        # 合并去重后按时间倒序输出；旧记录排前，保证最新信号在前
        merged = items + disk_tail
        merged.sort(key=lambda r: r.get("ts_ms") or 0, reverse=True)
        return merged[: max(1, min(limit, self._max))]

    def purge_source(self, source: str) -> int:
        """删除指定来源 (如 "mock") 的全部信号 (内存 + 落盘), 返回删除条数。

        测试页一键清空联动: mock 测试产生的信号是测试数据, 不应留在
        今日信号列表里污染真实信号; 原子替换重写 JSONL。
        """
        with self._lock:
            kept_mem = [r for r in self._recent if r.get("source") != source]
            mem_removed = len(self._recent) - len(kept_mem)
            self._recent.clear()
            self._recent.extend(kept_mem)
            try:
                lines = self._path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return mem_removed  # 读不到文件时以内存计数兜底
            kept_lines: list[str] = []
            removed = 0
            for ln in lines:
                try:
                    rec = json.loads(ln)
                except json.JSONDecodeError:
                    continue  # 半行/坏行: 一并丢弃
                if rec.get("source") == source:
                    removed += 1  # 文件为唯一权威计数 (内存记录与文件重叠)
                    continue
                kept_lines.append(ln)
            try:
                tmp = self._path.with_suffix(self._path.suffix + ".tmp")
                tmp.write_text(
                    "\n".join(kept_lines) + ("\n" if kept_lines else ""), encoding="utf-8"
                )
                os.replace(tmp, self._path)
            except OSError as e:
                logger.warning("t_signal.jsonl purge write failed: %s", e)
            return removed

    def _prune_locked(self) -> None:
        """(调用方持锁) 保留最近 max_records 行, 避免文件无限膨胀。原子替换。"""
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        except OSError as e:
            logger.warning("t_signal.jsonl prune read failed: %s", e)
            return
        if len(lines) <= self._max:
            return
        kept = lines[-self._max:]
        try:
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("t_signal.jsonl prune write failed: %s", e)


# ================================================================
# 胜率反馈闭环: 信号结果标注 + 策略自适应降权
# ================================================================

class OutcomeTracker:
    """用分钟 bar 回看已推送信号的前向收益, 标注 hit/miss, 统计策略胜率。

    - 落库后 track(); 之后每轮 settle(): 找信号时刻 +5/+15/+30 分钟的分钟 bar
      收盘价, 计算前向收益; +15 分钟收益方向与 side 一致且幅度 >= HIT_PCT → hit。
    - 只取精确目标分钟，15 分钟先发布统计，30 分钟更新同一条记录。
    - 结果持久化 user_data/t_signal_outcomes.jsonl, 重启后仍可统计。
    - weight(): 近期胜率 <35% 的 (标的,策略) 打分 ×0.3 自动降权, >60% ×1.15。
    """

    WINDOWS_MIN = (5, 15, 30)
    HIT_PCT = 0.3             # +15 分钟方向收益达到 ±0.3% 记 hit
    MAX_RECORDS = 2000

    def __init__(self, data_dir: Path) -> None:
        self._lock = threading.Lock()
        self._path = data_dir / "user_data" / "t_signal_outcomes.jsonl"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._pending: dict[tuple[int, str, str], dict[str, Any]] = {}
        self._records: deque[dict[str, Any]] = deque(maxlen=self.MAX_RECORDS)
        self._load()

    def _load(self) -> None:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for ln in lines[-self.MAX_RECORDS:]:
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("settled"):
                self._records.append(rec)
                if rec.get("awaiting_30"):
                    item = dict(rec)
                    item.pop("r30", None)
                    self.track(item)

    def track(self, rec: dict[str, Any]) -> None:
        """信号推送成功后登记, 等待前向收益标注。"""
        key = (int(rec.get("ts_ms") or 0), str(rec.get("symbol")), str(rec.get("kind")))
        with self._lock:
            self._pending.setdefault(key, dict(rec))

    def settle(self, bar_store: IntradayKlineStore, now_ms: int) -> None:
        """每轮行情到达后调用: 尽力标注 pending 信号的前向收益。"""
        with self._lock:
            if not self._pending:
                return
            pending = dict(self._pending)
        updates = {}
        minute = now_ms // vw.MINUTE
        for key, rec in pending.items():
            ts, sym, _ = key
            price = _safe_float(rec.get("price"))
            targets = {w: vw.target_minute(sym, ts, w) for w in self.WINDOWS_MIN}
            # 完整分钟才可用。午休不消耗有效分钟，收盘前不足的窗口保持空值。
            due = [w for w, target in targets.items() if target is not None and target < minute]
            if not price or price <= 0 or all(target is None for target in targets.values()):
                with self._lock:
                    self._pending.pop(key, None)
                continue
            if not due or all(f"r{w}" in rec for w in due):
                continue
            bars = {b["ts_ms"] // vw.MINUTE: b.get("c") for b in bar_store.list_today(sym)}
            item = dict(rec)
            for w in due:
                if f"r{w}" in item:
                    continue
                value = bars.get(targets[w])
                item[f"r{w}"] = round((value / price - 1) * 100, 3) if value else None
            done = all(target is None or target < minute for target in targets.values())
            if 15 in due or done:
                r15 = item.get("r15")
                sign = {"buy": 1, "sell": -1}.get(item.get("side"))
                item["hit"] = sign * r15 >= self.HIT_PCT if sign and r15 is not None else None
                item["settled"] = True
                item["awaiting_30"] = not done
                updates[key] = {**dict.fromkeys(("r5", "r15", "r30")), **item}
            with self._lock:
                if done:
                    self._pending.pop(key, None)
                elif key in self._pending:
                    self._pending[key] = item
        if updates:
            with self._lock:
                for old in self._records:
                    key = (old.get("ts_ms"), old.get("symbol"), old.get("kind"))
                    if key in updates:
                        old.update(updates.pop(key))
                self._records.extend(updates.values())
                self._flush_locked()

    def _flush_locked(self) -> None:
        """内存已有有界全量记录，覆盖旧标签以免重复计入同一信号。"""
        try:
            tmp = self._path.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self._records),
                           encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("t_signal_outcomes.jsonl flush failed: %s", e)

    def purge_source(self, source: str) -> int:
        """删除指定来源 (如 "mock") 的登记与结果 (内存 + 落盘), 返回删除条数。"""
        removed = 0
        with self._lock:
            for key, rec in list(self._pending.items()):
                if rec.get("source") == source:
                    self._pending.pop(key, None)
                    removed += 1  # pending 未落盘, 与文件不重叠
            kept_rec = [r for r in self._records if r.get("source") != source]
            self._records.clear()
            self._records.extend(kept_rec)
            try:
                old_lines = [
                    ln for ln in self._path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
            except OSError:
                return removed
            kept_lines: list[str] = []
            for ln in old_lines:
                try:
                    r = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if r.get("source") == source:
                    removed += 1  # 文件为权威计数 (_records 与文件重叠, 不重复计)
                    continue
                kept_lines.append(ln)
            try:
                tmp = self._path.with_suffix(self._path.suffix + ".tmp")
                tmp.write_text(
                    "\n".join(kept_lines) + ("\n" if kept_lines else ""), encoding="utf-8"
                )
                os.replace(tmp, self._path)
            except OSError as e:
                logger.warning("t_signal_outcomes.jsonl purge write failed: %s", e)
        return removed

    def stats(self, days: int = 5) -> list[dict[str, Any]]:
        """近 N 天各 (标的, 策略) 胜率统计; 无方向信号 (hit=None) 不计入。"""
        cutoff = (time.time() - days * 86400) * 1000
        agg: dict[tuple[str, str], dict[str, Any]] = {}
        with self._lock:
            records = list(self._records)
        for rec in records:
            if int(rec.get("ts_ms") or 0) < cutoff:
                continue
            if rec.get("hit") is None or rec.get("source") == "mock":
                continue
            key = (str(rec.get("symbol")), str(rec.get("kind")))
            e = agg.setdefault(key, {
                "symbol": key[0], "kind": key[1], "kind_label": KIND_LABELS.get(key[1], key[1]),
                "n": 0, "wins": 0, "r15_sum": 0.0, "r15_n": 0, "direction_sum": 0.0,
            })
            e["n"] += 1
            e["wins"] += 1 if rec["hit"] else 0
            if rec.get("r15") is not None:
                e["r15_sum"] += float(rec["r15"])
                e["direction_sum"] += float(rec["r15"]) * (-1 if rec.get("side") == "sell" else 1)
                e["r15_n"] += 1
        out: list[dict[str, Any]] = []
        for e in agg.values():
            e["hit_rate"] = round(e["wins"] / e["n"], 3) if e["n"] else None
            e["avg_r15"] = round(e["r15_sum"] / e["r15_n"], 3) if e["r15_n"] else None
            total = e.pop("direction_sum")
            e["avg_direction_r15"] = round(total / e["r15_n"], 3) if e["r15_n"] else None
            e["damped"] = bool(
                e["kind"] not in vw.KINDS and e["n"] >= 8 and e["hit_rate"] is not None and e["hit_rate"] < 0.35
            )
            del e["r15_sum"], e["r15_n"]
            out.append(e)
        out.sort(key=lambda x: -x["n"])
        return out

    def weight(self, symbol: str, kind: str, min_n: int = 8) -> float:
        """自适应打分权重: 胜率过低降权 (噪音策略静默化), 过高小幅加权。"""
        if kind in vw.KINDS:
            return 1.0  # 新策略只统计，不按短期命中率调整触发分数
        for st in self.stats(days=10):
            if st["symbol"] == symbol and st["kind"] == kind and st["n"] >= min_n:
                if st["hit_rate"] is not None and st["hit_rate"] < 0.35:
                    return 0.3
                if st["hit_rate"] is not None and st["hit_rate"] > 0.6:
                    return 1.15
                break
        return 1.0


# ================================================================
# 持仓 T 列表 (独立配置, 每只独立 enabled)
# ================================================================


@dataclass
class PositionEntry:
    """持仓 T 标的条目。"""
    symbol: str
    name: str
    enabled: bool
    added_at: str                # ISO 时间戳, add 时填一次

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PositionTStore:
    """持仓 T 列表: data/user_data/position_t.json。

    与 watchlist 隔离:
      - watchlist 是用户浏览用的全集, 数量大, 不全做 T 监控;
      - position_t 是用户主动维护的「要做 T 的持仓」, 数量少, 持续监控。
    每个标的独立 enabled, 列表里 enabled=True 的标的才会被 poller 评估。

    数据拉取状态 (内存, 不持久化, 进程重启即清):
      - 'ok'      上轮 fetcher 返回了该 symbol 的 quote
      - 'failed'  上轮 enabled 且被请求但 fetcher 没返回 (代码错误/接口无数据/网络问题)
      - 'never'   从未拉过 (刚添加 / 全局未启动)
    """

    def __init__(self) -> None:
        # RLock: 同一线程可重入; 避免 add() / list_all() 等从内部调 _with_status() 时死锁
        self._lock = threading.RLock()
        self._path = settings.data_dir / "user_data" / "position_t.json"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: list[PositionEntry] = self._load()
        # 上次成功拉到数据的 ts_ms (供前端显示「最近一次拉到」)
        self._last_success_ms: dict[str, float] = {}
        # 每只标的的拉取状态: 'ok' / 'failed' / 'never'
        self._data_status: dict[str, str] = {}

    def _load(self) -> list[PositionEntry]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("position_t.json load failed: %s", e)
            return []
        if not isinstance(raw, dict) or not isinstance(raw.get("positions"), list):
            return []
        out: list[PositionEntry] = []
        for item in raw["positions"]:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            out.append(PositionEntry(
                symbol=symbol,
                name=str(item.get("name") or symbol),
                enabled=bool(item.get("enabled", True)),
                added_at=str(item.get("added_at") or ""),
            ))
        return out

    def _save_locked(self) -> None:
        payload = {"positions": [e.to_dict() for e in self._entries]}
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def list_all(self) -> list[dict[str, Any]]:
        """所有持仓 T 标的 (含 enabled=False 的); 用于 UI 展示。

        每条额外附 data_status + last_success_ms (供前端显示诊断徽章)。
        """
        with self._lock:
            return [
                {
                    **e.to_dict(),
                    "data_status": self._data_status.get(e.symbol, "never"),
                    "last_success_ms": self._last_success_ms.get(e.symbol, 0.0),
                }
                for e in self._entries
            ]

    def list_enabled_symbols(self) -> list[str]:
        """仅返回 enabled=True 的标的 symbol, 用于 poller 评估。"""
        with self._lock:
            return [e.symbol for e in self._entries if e.enabled]

    def get(self, symbol: str) -> dict[str, Any] | None:
        sym = symbol.strip().upper()
        with self._lock:
            for e in self._entries:
                if e.symbol == sym:
                    return e.to_dict()
        return None

    def _with_status(self, entry_dict: dict[str, Any]) -> dict[str, Any]:
        """给返回的 entry dict 补上 data_status + last_success_ms (前端期望 0 值兜底)。"""
        sym = entry_dict["symbol"]
        with self._lock:
            return {
                **entry_dict,
                "data_status": self._data_status.get(sym, "never"),
                "last_success_ms": self._last_success_ms.get(sym, 0.0),
            }

    def add(self, symbol: str, name: str | None = None) -> dict[str, Any]:
        """添加标的; 重复则保留原条目, 返回现有。"""
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("symbol 不能为空")
        if not is_supported_symbol(sym):
            raise ValueError(f"不支持的市场或格式: {sym} (本模块仅支持 A 股 / 港股 / 美股)")
        with self._lock:
            for e in self._entries:
                if e.symbol == sym:
                    return self._with_status(e.to_dict())  # 已存在, 返回原条目
            entry = PositionEntry(
                symbol=sym,
                name=name or sym,
                enabled=True,
                added_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._entries.append(entry)
            self._save_locked()
            return self._with_status(entry.to_dict())

    def remove(self, symbol: str) -> bool:
        sym = symbol.strip().upper()
        with self._lock:
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.symbol != sym]
            self._data_status.pop(sym, None)
            self._last_success_ms.pop(sym, None)
            if len(self._entries) < before:
                self._save_locked()
                return True
        return False

    def set_enabled(self, symbol: str, enabled: bool) -> dict[str, Any] | None:
        sym = symbol.strip().upper()
        with self._lock:
            for e in self._entries:
                if e.symbol == sym:
                    e.enabled = bool(enabled)
                    self._save_locked()
                    return self._with_status(e.to_dict())
        return None

    def reorder(self, symbols: list[str]) -> list[dict[str, Any]]:
        """按给定顺序重排全部持仓并落盘 (刷新/重启后保持)。"""
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            sym = str(raw or "").strip().upper()
            if not sym:
                raise ValueError("symbols 不能包含空值")
            if sym in seen:
                raise ValueError(f"symbols 包含重复标的: {sym}")
            seen.add(sym)
            normalized.append(sym)
        with self._lock:
            by_symbol = {e.symbol: e for e in self._entries}
            if set(normalized) != set(by_symbol):
                raise ValueError("symbols 必须包含当前全部持仓标的且不能遗漏")
            self._entries = [by_symbol[sym] for sym in normalized]
            self._save_locked()
            return self.list_all()

    def mark_tick_result(self, requested: set[str], succeeded: set[str], ts_ms: float) -> None:
        """每轮 poller 后调用: 更新每只标的的拉取状态。

        requested: 本轮请求过的所有 symbol (来自 enabled positions)
        succeeded: fetcher 实际返回了 quote 的 symbol
        ts_ms:    当前时间戳 (毫秒), 标记成功时间
        """
        with self._lock:
            for s in succeeded:
                self._data_status[s] = "ok"
                self._last_success_ms[s] = ts_ms
            for s in requested - succeeded:
                # 仅把 enabled 且拉失败的标 'failed' (不要覆盖刚加还没拉的)
                if self._data_status.get(s) != "never":
                    self._data_status[s] = "failed"

    def get_data_status(self, symbol: str) -> str:
        sym = symbol.strip().upper()
        with self._lock:
            return self._data_status.get(sym, "never")


# ================================================================
# 多股同列组合持久化 (后端)
# ================================================================

_GRID_PRESETS_LOCK = threading.RLock()
_MAX_GRID_PRESETS = 20


def _int_in_range(raw: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


class GridPresetStore:
    """多股同列已保存组合 (别名+行列+置顶选股+顺序): data/user_data/grid_presets.json。

    整包原子替换 (前端一次性 PUT 整个数组 + active_id)，换浏览器/清缓存不丢、
    多设备一致; 前端仍保留 localStorage 做首屏缓存/离线兜底。
    """

    def __init__(self, data_dir: Path | None = None) -> None:
        self._dir = Path(data_dir) if data_dir is not None else settings.data_dir

    @property
    def path(self) -> Path:
        return self._dir / "user_data" / "grid_presets.json"

    def get_state(self) -> dict[str, Any]:
        with _GRID_PRESETS_LOCK:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                return {"presets": [], "active_id": None, "updated_at": 0}
            if not isinstance(raw, dict):
                return {"presets": [], "active_id": None, "updated_at": 0}
            try:
                presets = self._clean_presets(raw.get("presets"))
            except ValueError:
                presets = []
            active_id = raw.get("active_id")
            if not isinstance(active_id, str) or not any(
                p["id"] == active_id for p in presets
            ):
                active_id = None
            try:
                updated_at = float(raw.get("updated_at") or 0)
            except (TypeError, ValueError):
                updated_at = 0.0
            return {"presets": presets, "active_id": active_id, "updated_at": updated_at}

    def put_state(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("payload 必须是对象")
        presets = self._clean_presets(payload.get("presets") or [])
        active_id = payload.get("active_id")
        if not isinstance(active_id, str) or not any(
            p["id"] == active_id for p in presets
        ):
            active_id = None
        state = {
            "presets": presets,
            "active_id": active_id,
            "updated_at": int(time.time() * 1000),
        }
        with _GRID_PRESETS_LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        return state

    @staticmethod
    def _clean_presets(raw: Any) -> list[dict[str, Any]]:
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise ValueError("presets 必须是数组")
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _symbols(v: Any) -> list[str]:
            if not isinstance(v, list):
                return []
            syms = [
                str(x).strip().upper()
                for x in v
                if isinstance(x, str) and str(x).strip()
            ]
            return syms[:100]

        for item in raw:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()[:64]
            name = str(item.get("name") or "").strip()[:24]
            if not pid or not name or pid in seen:
                continue
            seen.add(pid)
            entry: dict[str, Any] = {
                "id": pid,
                "name": name,
                "cols": _int_in_range(item.get("cols"), 1, 5, 2),
                "rows": _int_in_range(item.get("rows"), 1, 5, 2),
                "pinned": _symbols(item.get("pinned")),
                "order": _symbols(item.get("order")),
            }
            updated = item.get("updatedAt")
            if isinstance(updated, (int, float)) and updated > 0:
                entry["updatedAt"] = int(updated)
            out.append(entry)
            if len(out) >= _MAX_GRID_PRESETS:
                break
        return out


# ================================================================
# 分钟 bar 归约 (1 分钟 OHLC + 分钟量差分 + 跨日持久化)
# ================================================================


class IntradayKlineStore:
    """分钟 bar 缓存 — 每个标的独立 deque, 按 ts_ms 排序。

    设计要点:
      - 不依赖项目 TickFlow 分钟 K (kline_minute parquet); 用户用免费行情时也能用。
      - 数据点由统一行情驱动链路写入 (on_realtime_df / _tick)；同一分钟合并
        为一根 OHLC bar (行情 volume 是全日累计量, 分钟量 = 相邻累计量差分)。
      - 仅保留当日数据: 逐标的按交易日清空 (进程持续运行也能跨日); 进程重启后清空。
      - 可选跨日持久化 (data_dir 注入时启用): 每标的一天一个 JSONL
        (user_data/t_minute_bars/<symbol>.jsonl), 保留最近 8 个交易日,
        供真量比的「过去 5 日同时段分钟均量」查询; mock 虚拟行情不落盘。
    """

    MAX_POINTS = 480  # 日内上限 (1 分钟 bar ≈ 240 根, 留冗余)
    PERSIST_DAYS = 8  # 持久化保留的交易日数

    def __init__(self, data_dir: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._bars: dict[str, deque[dict[str, Any]]] = {}
        self._dates: dict[str, str] = {}
        # 分钟量差分依赖上一笔累计量
        self._last_cum: dict[str, float] = {}
        # 持久化 (data_dir=None 时禁用, 兼容旧构造)
        self._persist_dir = (data_dir / "user_data" / "t_minute_bars") if data_dir else None
        self._persist_cache: dict[str, dict[str, dict[int, dict[str, Any]]]] = {}
        self._persist_loaded: set[str] = set()

    # ── 写入 ─────────────────────────────────────────────────
    def append(
        self,
        symbol: str,
        ts_ms: int,
        price: float,
        volume: float | None = None,
        persist: bool = False,
    ) -> None:
        """写入一笔快照; 同一分钟合并进同一根 bar。

        volume: 全日累计成交量 (手); 分钟量 v = 当前累计 - 上一分钟末累计,
        在下一分钟首笔到达时定稿 (本分钟内为渐进近似值)。
        persist: 仅 real 链路传 True; mock 虚拟时间不落盘, 不污染历史。
        """
        price_f = _safe_float(price)
        if price_f is None or price_f <= 0:
            return
        cum = _safe_float(volume)
        # 交易日按行情 ts_ms 判定 (而非挂钟): mock 回放历史日期时与真实
        # 当日 bar 隔离, 不会把 21 号的内存 bar 混进 18 号回放的指标窗口
        try:
            bar_day = str(trade_date_of_ms(ts_ms, symbol))
        except (OSError, OverflowError, ValueError):
            bar_day = datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            if bar_day != self._dates.get(symbol):
                self._bars.pop(symbol, None)
                self._last_cum.pop(symbol, None)
                self._dates[symbol] = bar_day
            dq = self._bars.setdefault(symbol, deque(maxlen=self.MAX_POINTS))
            minute = ts_ms // 60_000
            bar = dq[-1] if dq else None

            if bar is not None and bar["ts_ms"] // 60_000 == minute:
                # 同一分钟: 合并 OHLC, 更新累计量
                bar["ts_ms"] = int(ts_ms)
                bar["price"] = float(price_f)
                bar["c"] = float(price_f)
                bar["h"] = max(float(bar["h"]), float(price_f))
                bar["l"] = min(float(bar["l"]), float(price_f))
                if cum is not None:
                    bar["volume"] = float(cum)
                    prev_cum = self._last_cum.get(symbol)
                    if prev_cum is not None and cum >= prev_cum:
                        bar["v"] = float(cum - prev_cum)
            else:
                # 新分钟: 上一分钟量定稿 = 当前累计 - 上一分钟末累计
                if bar is not None and cum is not None:
                    prev_cum = self._last_cum.get(symbol)
                    if prev_cum is not None and cum >= prev_cum:
                        bar["v"] = float(cum - prev_cum)
                v = None
                if cum is not None:
                    prev_cum = self._last_cum.get(symbol)
                    if prev_cum is not None and cum >= prev_cum:
                        # 新分钟首笔的渐进分钟量 (同分钟后续快照继续放大)
                        v = float(cum - prev_cum)
                    self._last_cum[symbol] = float(cum)
                dq.append({
                    "ts_ms": int(ts_ms),
                    "price": float(price_f),
                    "volume": float(cum) if cum is not None else None,
                    "o": float(price_f),
                    "h": float(price_f),
                    "l": float(price_f),
                    "c": float(price_f),
                    "v": v,
                })
                if persist and self._persist_dir is not None:
                    self._persist_bar_locked(symbol, dq[-1])

    # ── 读取 ─────────────────────────────────────────────────
    def clear_memory(self) -> int:
        """清空全部内存分钟 bar (不删持久化文件), 返回清除的 bar 数。

        mock 测试清理用: 内存 bar 不区分 real/mock 来源, 全清后 real 链路
        下一轮 tick 自动重建 (约 1 分钟内恢复); 磁盘上的 real 历史不受影响。
        """
        with self._lock:
            n = sum(len(dq) for dq in self._bars.values())
            self._bars.clear()
            self._last_cum.clear()
            return n

    def list_today(self, symbol: str) -> list[dict[str, Any]]:
        with self._lock:
            dq = self._bars.get(symbol)
            if not dq:
                return []
            return [dict(b) for b in dq]

    def same_minute_vol_avg(
        self,
        symbol: str,
        minute_of_day: int,
        days: int = 5,
        before_date: str | None = None,
    ) -> float | None:
        """before_date 之前 N 个交易日中该分钟量的均值; 无历史返回 None。

        minute_of_day: 0-1439, 由 bar ts 推导 (本地时区)。
        before_date: 截止交易日 (YYYY-MM-DD, 不含当日); 缺省用进程当前日期。
            mock 回放历史日期时由调用方传入回放日, 避免引用回放日之后的未来数据。
        """
        if self._persist_dir is None:
            return None
        with self._lock:
            history = self._load_persist_locked(symbol)
            cutoff = before_date or self._dates.get(symbol)
            days_sorted = sorted(
                d for d in history
                if d and history[d] and (not cutoff or d < cutoff)
            )
            vals: list[float] = []
            for d in reversed(days_sorted):
                if len(vals) >= days:
                    break
                bar = history[d].get(minute_of_day)
                if bar and bar.get("v") is not None and float(bar["v"]) > 0:
                    vals.append(float(bar["v"]))
            if not vals:
                return None
            return sum(vals) / len(vals)

    # ── 持久化 ───────────────────────────────────────────────
    def _persist_bar_locked(self, symbol: str, bar: dict[str, Any]) -> None:
        """(调用方持锁) 今日 bar 写入缓存并全量重写当日文件 (量小: ≤240 行/天)。"""
        assert self._persist_dir is not None
        day = self._dates[symbol]
        try:
            dt = vw.local(symbol, int(bar["ts_ms"]))
            minute_of_day = dt.hour * 60 + dt.minute
        except (OSError, OverflowError, ValueError):
            return
        sym_cache = self._persist_cache.setdefault(symbol, {})
        day_map = sym_cache.setdefault(day, {})
        day_map[minute_of_day] = {
            "ts_ms": int(bar["ts_ms"]),
            "o": bar.get("o"), "h": bar.get("h"), "l": bar.get("l"), "c": bar.get("c"),
            "v": bar.get("v"),
        }
        path = self._persist_dir / f"{symbol}.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                json.dumps({"d": day, **b}, ensure_ascii=False)
                for _, b in sorted(day_map.items())
            ]
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("t_minute_bars persist failed (%s): %s", symbol, e)

    def _load_persist_locked(self, symbol: str) -> dict[str, dict[int, dict[str, Any]]]:
        """(调用方持锁) 惰性加载该标的的历史 bar; 超 PERSIST_DAYS 天裁剪。"""
        if symbol in self._persist_loaded or self._persist_dir is None:
            return self._persist_cache.setdefault(symbol, {})
        self._persist_loaded.add(symbol)
        path = self._persist_dir / f"{symbol}.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        history: dict[str, dict[int, dict[str, Any]]] = self._persist_cache.setdefault(symbol, {})
        for ln in lines:
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            d = str(rec.get("d") or "")
            if not d:
                continue
            try:
                ts = int(rec.get("ts_ms") or 0)
                dt = vw.local(symbol, ts)
                minute = dt.hour * 60 + dt.minute
            except (OSError, OverflowError, ValueError):
                continue
            history.setdefault(d, {})[minute] = {
                "ts_ms": ts,
                "o": rec.get("o"), "h": rec.get("h"), "l": rec.get("l"), "c": rec.get("c"),
                "v": rec.get("v"),
            }
        # 裁剪: 只留最近 PERSIST_DAYS 天
        days_sorted = sorted(history)
        if len(days_sorted) > self.PERSIST_DAYS:
            for d in days_sorted[: -self.PERSIST_DAYS]:
                del history[d]
        return history


# ================================================================
# 飞书推送 (复用项目 webhook_adapter)
# ================================================================

class FeishuPusher:
    """通过 webhook_adapter.send_feishu_card 推送卡片; fire-and-forget。

    on_fail: 可选回调 (推送失败时调用, 参数为失败的信号组), 供 poller
    回滚信号闸门快照 — 推送失败不再导致信号永久丢失。
    注意: webhook 未配置不算失败 (用户没开推送, 回滚会导致条件持续期间
    每轮重复触发落库, 得不偿失)。
    """

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="t-signal-feishu")
        self.on_fail: Any = None  # Callable[[list[TSignal]], None] | None

    def push(self, signals: list[TSignal]) -> None:
        if not signals:
            return
        # 按 symbol 分组: 同一标的同一轮多条信号合并到一张卡片, 避免刷屏
        grouped: dict[str, list[TSignal]] = {}
        for s in signals:
            grouped.setdefault(s.symbol, []).append(s)
        for sym, group in grouped.items():
            self._executor.submit(self._send_group, sym, group)

    def _send_group(self, symbol: str, group: list[TSignal]) -> None:
        # 延迟导入: 减少模块加载时耦合, 推送失败也不影响主流程
        try:
            from app.services import preferences
            from app.services.webhook_adapter import send_feishu_card
        except ImportError as e:
            logger.debug("webhook_adapter import failed: %s", e)
            return

        url = preferences.get_feishu_webhook_url()
        secret = preferences.get_feishu_webhook_secret()
        if not url:
            return  # 未配置就不推 (主流程不报错, 也不回滚)

        first = group[0]
        ts = datetime.fromtimestamp(first.ts_ms / 1000).strftime("%H:%M:%S")
        sign = "+" if first.change_pct > 0 else ""
        mock_tag = "[MOCK] " if first.source == "mock" else ""
        score_tag = f" · 共振 {first.score:.0f} 分" if first.score else ""
        name_part = (f"{first.name} ({symbol})"
                     if first.name and first.name != symbol else symbol)
        side_label = {"buy": "买入", "sell": "卖出"}.get(first.side, "")
        side_part = f"{side_label} " if side_label else ""
        title = f"{mock_tag}[T 信号] {side_part}{name_part} {sign}{first.change_pct:.2f}%"
        subtitle = f"{ts} · 现价 {first.price:.2f} · {KIND_LABELS.get(first.kind, first.kind)}{score_tag}"
        lines = [
            f"- **{KIND_LABELS.get(s.kind, s.kind)}** ({s.severity})\n  {s.detail}"
            for s in group
        ]
        if first.daily_hint:
            lines.append(f"- **日线定调**\n  {first.daily_hint}")
        body = "\n".join(lines)
        # 失败静默 (webhook_adapter 内部有重试 + WARNING 日志)
        ok = send_feishu_card(url, title, subtitle, body, secret)
        if not ok and self.on_fail is not None:
            try:
                self.on_fail(group)
            except Exception as e:  # 回滚失败不影响主流程
                logger.warning("t-signal push rollback callback failed: %s", e)


class _TSignalRuntime:
    """单一行情来源 (real/mock) 的评估与闸门运行态，互不污染。"""

    def __init__(self, intraday: IntradayKlineStore) -> None:
        self.intraday = intraday
        self.evaluator = SignalEvaluator(bar_store=intraday)
        self.gate = SignalGate()
        self.last_symbol_fire: dict[str, float] = {}
        self.symbol_day_budget: dict[str, int] = {}
        self.last_side_signal: dict[str, TSignal] = {}
        self.last_mock_now_ms = 0

    def reset_runtime(self) -> int:
        self.gate.reset()
        self.evaluator.reset_runtime()
        self.last_symbol_fire.clear()
        self.symbol_day_budget.clear()
        self.last_side_signal.clear()
        self.last_mock_now_ms = 0
        return self.intraday.clear_memory()

    def export_state(self) -> dict[str, Any]:
        """导出跨进程重启需保留的闸门/冷却状态 (JSON 可序列化)。

        进程重启(uvicorn --reload / 手动重启)会清空内存态, 若不落盘,
        重启后同一档位仍成立的条件会立刻再次 fire → 同一价位秒级重复推送。
        """
        snap = self.gate.snapshot()

        def _enc(d: dict[Any, Any]) -> list[Any]:
            return [[list(k) if isinstance(k, tuple) else k, v] for k, v in d.items()]

        return {
            "active": _enc(snap["active"]),
            "last_fire": _enc(snap["last_fire"]),
            "day": snap["day"],
            "last_symbol_fire": dict(self.last_symbol_fire),
            "symbol_day_budget": dict(self.symbol_day_budget),
            "last_side_signal": {
                sym: {
                    "side": s.side,
                    "price": s.price,
                    "score": s.score,
                    "ts_ms": s.ts_ms,
                }
                for sym, s in self.last_side_signal.items()
            },
        }

    def import_state(self, state: dict[str, Any]) -> bool:
        """从 export_state() 结果恢复; 仅恢复「今天」的状态 (跨日作废)。"""
        if not isinstance(state, dict):
            return False
        day = str(state.get("day") or "")
        symbols = state.get("last_symbol_fire") or {}
        if not isinstance(symbols, dict) or not day:
            return False
        if not any(day == str(current_trade_date(str(sym))) for sym in symbols or [""]):
            return False

        def _dec(items: Any) -> dict[Any, Any]:
            out: dict[Any, Any] = {}
            for item in items or []:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                k, v = item
                if isinstance(k, list):
                    k = tuple(k)
                out[k] = v
            return out

        active = _dec(state.get("active"))
        last_fire = _dec(state.get("last_fire"))
        try:
            self.gate.restore({"active": active, "last_fire": last_fire, "day": day})
            self.last_symbol_fire = {
                str(k): float(v) for k, v in (state.get("last_symbol_fire") or {}).items()
            }
            self.symbol_day_budget = {
                str(k): int(v) for k, v in (state.get("symbol_day_budget") or {}).items()
            }
            restored_side: dict[str, TSignal] = {}
            for sym, d in (state.get("last_side_signal") or {}).items():
                if not isinstance(d, dict):
                    continue
                restored_side[str(sym)] = TSignal(
                    kind="",
                    symbol=str(sym),
                    name="",
                    ts_ms=int(d.get("ts_ms") or 0),
                    price=float(d.get("price") or 0),
                    prev_close=0.0,
                    change_pct=0.0,
                    detail="",
                    severity="",
                    source="real",
                    side=str(d.get("side") or ""),
                    score=float(d.get("score") or 0),
                )
            self.last_side_signal = restored_side
        except Exception as e:  # noqa: BLE001
            logger.warning("t-signal: 恢复运行时状态失败: %s", e)
            return False
        return True


# ================================================================
# 后台轮询线程
# ================================================================

class TSignalPoller:
    """单例: 后台线程轮询持仓 T 列表 → 评估 → 共振打分 → 闸门 → 推送 → 落盘 + 攒分钟 bar。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._fetcher = QuoteFetcher()
        self._intraday = IntradayKlineStore(settings.data_dir)
        # mock 与 real 各自持有评估窗口/闸门/日预算/最近信号/分钟 bar，
        # 避免测试页回放消耗真实行情的当日信号预算或残留未来时间戳。
        self.book = CycleBook(settings.data_dir)
        self._real = _TSignalRuntime(self._intraday)
        self._mock = _TSignalRuntime(IntradayKlineStore(None))
        self._store = SignalStore(settings.data_dir)
        self._positions = PositionTStore()
        self._outcomes = OutcomeTracker(settings.data_dir)
        self._pusher = FeishuPusher()
        self._pusher.on_fail = self._on_push_fail
        # 闸门/冷却状态持久化: 重启(--reload)后恢复今日状态, 避免同一档位重复 fire
        self._runtime_state_path = (
            settings.data_dir / "user_data" / "t_signal_runtime_state.json"
        )
        self._runtime_state_lock = threading.Lock()
        self._runtime_state_sig = ""
        self._restore_real_runtime_state()
        # 推送失败回滚: (runtime, 闸门快照, 回滚信号数); 由 _score_and_gate 在放行后写入
        self._pending_rollback: tuple[_TSignalRuntime, dict, Any] | None = None
        # 今日信号计数会被内部轮询线程与调度器线程并发读写，用锁保护
        self._signals_lock = threading.Lock()
        self._signals_today = 0
        self._signals_today_date = ""

    @property
    def _evaluator(self) -> SignalEvaluator:
        return self._real.evaluator

    @property
    def _gate(self) -> SignalGate:
        return self._real.gate

    def _runtime(self, source: str) -> _TSignalRuntime:
        return self._real if source == "real" else self._mock

    def budget_status(self, source: str) -> dict[str, dict[str, Any]]:
        """与放行逻辑共用计数，不从截断或筛选后的信号列表反推。"""
        runtime = self._runtime(source)
        now_ms = runtime.last_mock_now_ms if source == "mock" else int(time.time() * 1000)
        if not now_ms:
            return {}
        cfg = load_config()
        counts = runtime.symbol_day_budget.copy()
        result = {}
        for symbol in self._positions.list_enabled_symbols():
            setting = resolve_symbol_config(cfg, symbol)["max_daily_signals_per_symbol"]
            cap, total, next_at = signal_budget(symbol, now_ms, setting)
            day = trade_date_of_ms(now_ms, symbol)
            result[symbol] = {
                "used": counts.get(f"{day}|{symbol}", 0),
                "cap": cap, "total": total, "next_at": next_at,
            }
        return result

    def _restore_real_runtime_state(self) -> None:
        """启动时恢复今日闸门/冷却状态 (仅 real; mock 虚拟时钟状态不落盘)。"""
        try:
            if not self._runtime_state_path.exists():
                return
            raw = json.loads(self._runtime_state_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            logger.debug("t-signal runtime state load failed: %s", e)
            return
        state = raw.get("real") if isinstance(raw, dict) else None
        if not isinstance(state, dict):
            return
        if self._real.import_state(state):
            self._runtime_state_sig = json.dumps(state, ensure_ascii=False, sort_keys=True)
            logger.info(
                "t-signal: 已恢复重启前的闸门/冷却状态 (day=%s, active=%d)",
                state.get("day"), len(state.get("active") or []),
            )

    def _persist_real_runtime_state(self) -> None:
        """状态变化时才写盘; 先于 t_signals.jsonl 写入, 减少重启竞态。"""
        try:
            state = self._real.export_state()
            sig = json.dumps(state, ensure_ascii=False, sort_keys=True)
            if sig == self._runtime_state_sig:
                return
            with self._runtime_state_lock:
                self._runtime_state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._runtime_state_path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps({"real": state}, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(tmp, self._runtime_state_path)
                self._runtime_state_sig = sig
        except Exception as e:  # noqa: BLE001
            logger.debug("t-signal runtime state persist failed: %s", e)

    def _sync_daily_repo(self) -> None:
        repo = _get_repo_from_app()
        if repo is None:
            return
        for runtime in (self._real, self._mock):
            if runtime.evaluator.daily_repo is None:
                runtime.evaluator.daily_repo = repo

    @property
    def running(self) -> bool:
        return self._running

    def positions(self) -> PositionTStore:
        return self._positions

    def intraday(self) -> IntradayKlineStore:
        return self._intraday

    def signal_store(self) -> SignalStore:
        return self._store

    def outcomes(self) -> OutcomeTracker:
        return self._outcomes

    def clear_mock_test_data(self) -> dict[str, int]:
        """清空 mock 测试产生的全部运行时状态与落盘记录 (测试页一键清空联动)。

        - 信号库/胜率库中 source=mock 的记录 (t_signals.jsonl / outcomes)
        - 闸门与评估器进程内状态: 同一交易日重跑 mock 时, 残留的 active
          不会吞掉首报 (价格走势相同 → 条件一直成立 → 永远静默)
        - mock 独立运行态 (评估窗口/闸门/日预算/最近信号/内存分钟 bar);
          real 运行态与磁盘历史不受影响
        """
        removed_signals = self._store.purge_source("mock")
        removed_outcomes = self._outcomes.purge_source("mock")
        # 今日计数同步扣减 mock 部分，否则「信号配置 · 今日信号」会残留旧 run 的计数
        with self._signals_lock:
            if self._signals_today_date == datetime.now().strftime("%Y-%m-%d"):
                self._signals_today = max(0, self._signals_today - removed_signals)
        memory_bars = self._mock.reset_runtime()
        logger.info(
            "t_signal: 已清理 mock 测试数据 (信号 %d 条, 胜率记录 %d 条, 内存 bar %d 根)",
            removed_signals, removed_outcomes, memory_bars,
        )
        return {
            "signals": removed_signals,
            "outcomes": removed_outcomes,
            "memory_bars": memory_bars,
        }

    def _count_signals(self, n: int) -> None:
        """今日信号计数（按行情交易日跨日重置），线程安全。"""
        today = _signal_session_day()
        with self._signals_lock:
            if self._signals_today_date != today:
                self._signals_today_date = today
                self._signals_today = 0
            self._signals_today += n

    def status(self) -> dict[str, Any]:
        cfg = load_config()
        all_positions = self._positions.list_all()
        with self._signals_lock:
            signals_today = self._signals_today
        return {
            "running": self._running,
            "interval_sec": cfg["interval_sec"],
            "last_fetch_ms": round(self._fetcher.last_fetch_ms, 0),
            "last_fetch_error": self._fetcher.last_error,
            "signals_today": signals_today,
            "position_count": len(all_positions),
            "enabled_position_count": sum(1 for p in all_positions if p.get("enabled")),
            "auto_push_to_feishu": cfg["auto_push_to_feishu"],
            "feishu_webhook_configured": self._feishu_configured(),
        }

    @staticmethod
    def _feishu_configured() -> bool:
        try:
            from app.services import preferences

            return bool(preferences.get_feishu_webhook_url())
        except Exception:
            return False

    def start(self) -> dict[str, Any]:
        """启动轮询线程: 不再需要全局 enabled (由每只标的 enabled 决定)。"""
        with self._lock:
            if self._running:
                return {"ok": True, "already_running": True}
            cfg = load_config()
            self._interval = max(1, int(cfg["interval_sec"]))
            self._running = True
            self._thread = threading.Thread(target=self._loop, daemon=True, name="t-signal-poll")
            self._thread.start()
        logger.info("T signal poller started, interval=%ds", self._interval)
        return {"ok": True, "interval_sec": self._interval}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running:
                return {"ok": True, "already_stopped": True}
            self._running = False
            thread = self._thread
        if thread:
            thread.join(timeout=10)
        self._thread = None
        logger.info("T signal poller stopped")
        return {"ok": True}

    def _loop(self) -> None:
        """主循环: 间隔由 config.interval_sec 决定, 退出条件 self._running=False。

        单标的 fetch 失败时继续下一轮 (失败静默), 不让单点拉取失败杀死轮询。
        """
        while self._running:
            try:
                self._tick()
            except Exception as e:
                logger.warning("t_signal poll tick failed: %s", e)
            # 可中断 sleep: 每 200ms 检查一次停止标志
            slept = 0.0
            while slept < self._interval and self._running:
                time.sleep(0.2)
                slept += 0.2

    def _tick(self) -> None:
        cfg = load_config()

        # 持仓 T 列表 (仅 enabled=True)
        symbols = self._positions.list_enabled_symbols()
        # 按每只标的所属市场判断休市，不能用「任一市场开市」统一放行：
        # A 股 15:00 收盘后港股仍交易时，A 股持仓不该继续轮询/发信号。
        if cfg["trading_hours_only"]:
            symbols = [s for s in symbols if is_symbol_trading_now(s)]
        if not symbols:
            return

        quotes = self._fetcher.fetch(symbols)
        now_ms = int(time.time() * 1000)

        # 标记每只标的的拉取状态 (失败也能被前端感知, 避免静默无数据)
        self._positions.mark_tick_result(
            requested=set(symbols),
            succeeded=set(quotes.keys()),
            ts_ms=now_ms,
        )

        if not quotes:
            return  # 整批失败, 但 mark_tick_result 已记录失败状态, 可以 return

        # ── 攒分钟 bar: 同一分钟合并为 OHLC, 分钟量=累计量差分; real 链路持久化 ──
        for sym, raw in quotes.items():
            now_price = self._safe_float(raw.get("now"))
            if now_price is None and sym.endswith(".HK"):
                now_price = self._safe_float(raw.get("price"))
            volume = self._safe_float(raw.get("volume"))
            if now_price is not None:
                self._intraday.append(sym, now_ms, now_price, volume, persist=True)

        self._sync_daily_repo()
        signals = self._evaluator.evaluate(quotes, cfg, now_ms)

        # 共振打分 + 边沿闸门过滤 + 落盘 + 计数 + 胜率登记
        accepted = self._process_real(signals, quotes, cfg, now_ms)

        # 今日计数
        self._count_signals(len(accepted))

        # 推送 (异步 fire-and-forget; 受全局/单票 auto_push_to_feishu 控制); 低分单策略只落记录
        to_push = self._select_push_signals(accepted, cfg)
        if to_push:
            self._pusher.push(to_push)

        # 胜率回看: 用最新分钟 bar 标注历史信号前向收益 (real 时钟)
        self._outcomes.settle(self._intraday, now_ms)

    # ── 统一行情模块接入 ───────────────────────────────────────
    # 当 free_realtime 模块的 position_t 开关开启时，由统一调度器驱动评估，
    # 不再使用内部 _tick 自轮询路径（避免重复拉取与节奏冲突）。
    def on_realtime_df(self, df, source: str = "real") -> None:
        """从统一行情调度器接收标准化 DataFrame 并评估信号。

        与 _tick 共用评估/落盘/推送逻辑，仅替换数据源 (调度器→本模块)。
        source: "real"（主调度器）或 "mock"（测试页 mock 循环）。
        线程：由调度器后台线程调用，无需另起线程。
        双链路互斥: 调度器开始喂数据时自动停掉 /start 兜底自轮询线程,
        避免同标的重复请求外部行情源 (仅靠 cooldown 去重信号、不去重请求)。
        """
        if df is None or df.is_empty():
            return
        if self._running:
            logger.info("t_signal: 统一行情调度器已喂数据, 自动停掉兜底自轮询线程")
            self.stop()
        cfg = load_config()
        # 与 _tick 不同：trading_hours_only 由统一调度器负责，此处不再二次过滤
        # 仅校验：统一行情模块下 position_t 全局开关必须开启
        if not fr_config.get_module_enabled("position_t"):
            return

        # 转换：标准化 DataFrame → {symbol: raw_dict}（与 _tick 输入格式一致）
        # 同时只处理本模块持仓 T 列表中的标的
        enabled_symbols = set(self._positions.list_enabled_symbols())
        if not enabled_symbols:
            return
        quotes: dict[str, dict[str, Any]] = {}
        skipped_delayed_hk: set[str] = set()
        # 腾讯港股免费行情约滞后 15 分钟，配置了新浪时实时信号只用新浪，避免
        # 滞后价与跨源累计量差分制造重复 B/S 或虚假量价背离。
        prefer_sina_hk = "sina" in fr_config.get_sources()
        # mock tick 的 ts_ms 是虚拟时钟时间，分时攒点用它；real 用真实挂钟
        first_ts_ms = 0
        for row in df.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            if sym not in enabled_symbols:
                continue
            # real 链路按标的所属市场休市：混合批次里已收盘市场的最后快照
            # 不能再触发信号。mock 虚拟时钟不受此限制。
            if source == "real" and not is_symbol_trading_now(sym):
                continue
            if (
                source == "real"
                and prefer_sina_hk
                and sym.upper().endswith(".HK")
                and str(row.get("source") or "").lower() == "tencent"
            ):
                skipped_delayed_hk.add(sym)
                continue
            if not first_ts_ms:
                first_ts_ms = int(row.get("ts_ms") or 0)
            quotes[sym] = {
                "now": row.get("last_price"),
                "asset_type": row.get("asset_type"),
                # 昨收: 评估器涨跌幅口径依赖 prev_close; 缺失会导致全部信号被跳过
                "close": row.get("prev_close"),
                "name": row.get("name"),
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "volume": row.get("volume"),
                "amount": row.get("amount"),
                # 大单买卖盘（三件套原依赖 easyquotation 字段）
                "bid1_price": row.get("bid1_price"),
                "ask1_price": row.get("ask1_price"),
                "bid1_volume": row.get("bid1_volume"),
                "ask1_volume": row.get("ask1_volume"),
            }
        if not quotes:
            return
        runtime = self._runtime(source)
        # mock tick 带虚拟时钟 ts_ms，分时攒点用它（与真实挂钟区分，曲线时间轴正确）
        now_ms = first_ts_ms if (source == "mock" and first_ts_ms) else int(time.time() * 1000)
        if source == "mock" and first_ts_ms:
            if runtime.last_mock_now_ms and now_ms < runtime.last_mock_now_ms:
                # 虚拟时钟回退 (切换回放日期/重新回放): 上一轮闸门/窗口/分钟 bar
                # 不能沿用, 否则残留 active 与未来时间戳会吞掉新一轮全部信号
                runtime.reset_runtime()
                logger.info("t_signal: mock 回放时钟回退, 已复位运行时状态")
            runtime.last_mock_now_ms = now_ms
        self._positions.mark_tick_result(
            requested=enabled_symbols - skipped_delayed_hk,
            succeeded=set(quotes.keys()),
            ts_ms=now_ms,
        )
        # 分钟 bar 攒点 (real 持久化; mock 虚拟时间不落盘, 不污染真量比历史)
        for sym, raw in quotes.items():
            now_price = _safe_float(raw.get("now"))
            volume = _safe_float(raw.get("volume"))
            if now_price is not None and not runtime.evaluator._is_premarket(now_ms, sym):
                runtime.intraday.append(sym, now_ms, now_price, volume, persist=(source == "real"))

        # mock 链路跳过语境修正层 (regime/时段/买卖流为真实微观结构设计,
        # 对合成随机游走只有噪声抑制效果; 阈值处单策略 60 分可直接过共振线)
        self._sync_daily_repo()
        signals = runtime.evaluator.evaluate(quotes, cfg, now_ms, context=(source == "real"))
        # mock 链路：虚拟行情产生的信号打 source 标记（落库/推送均可区分）
        if source != "real":
            for s in signals:
                s.source = source
        # 共振打分 + 边沿闸门过滤 + 落盘 + 计数 + 胜率登记
        accepted = (self._process_real(signals, quotes, cfg, now_ms) if source == "real"
                    else self._score_and_gate(signals, cfg, now_ms=now_ms, source=source))

        # 今日计数
        self._count_signals(len(accepted))

        to_push = self._select_push_signals(accepted, cfg)
        if to_push:
            self._pusher.push(to_push)

        # 胜率回看: 仅 real 时钟 (mock 虚拟时间会让真实 pending 信号被错误标注)
        if source == "real":
            self._outcomes.settle(self._intraday, now_ms)

    def _process_real(self, signals, quotes, cfg, now_ms):
        self.book.refs.observe(quotes, now_ms)
        active = {sym for sym, p in self.book.snapshot().items() if p["active"]}
        candidates = []
        risk = Risk.model_validate(cfg.get("risk", {}))
        for s in signals:
            sym = s.symbol
            if sym in active or (s.phase and self.book.error):
                continue
            sc = resolve_symbol_config(cfg, sym)
            mode = sc.get("trade_mode", "base")
            if s.phase == "open":
                raw = quotes.get(sym, {})
                fallback = "etf" if raw.get("asset_type") == "etf" and not sym.endswith(".US") else "stock"
                asset = sc.get("trade_asset", {"513310.SH": "etf_t0", "588330.SH": "etf"}.get(sym, fallback))
                lot = sc.get("trade_lot", 100)
                order = Replay(asset=asset, lot=lot, qty=1, inventory=10_000_000,
                               cross_border=sc.get("cross_border", False))
                completed = [b for b in self._intraday.list_today(sym)
                             if b["ts_ms"] // vw.MINUTE < now_ms // vw.MINUTE]
                points = list(vw.points(sym, completed))
                if len(points) < 14 or points[-1].index - points[-14].index != 13:
                    continue
                state = self.book.account(trade_date_of_ms(now_ms, sym))
                proposal = plan(sym, order, risk, state, s.price, vw.atr(points), s.side, mode,
                                ts=now_ms, ref=self.book.refs.get(sym))
                if not proposal.qty:
                    self.book.block(sym, now_ms, proposal.reason)
                    continue
                self.book.block(sym, now_ms, "")
                s.proposal = dict(**proposal.model_dump(), asset=asset, lot=lot, mode=mode)
                s.detail += (f" · {'空仓日内' if mode == 'day' else '底仓做 T'}"
                             f" · 上限 {proposal.qty} · 参考止损 {proposal.stop:.4f}"
                             f" · 计划风险 ¥{proposal.loss:.2f}（需核对可卖数量）")
                if proposal.premium is not None:
                    s.detail += f" · 折溢价 {proposal.premium:+.2f}%"
            elif s.side in ("buy", "sell") and (
                mode == "day" or self.book.account(trade_date_of_ms(now_ms, sym)).reason(risk)
            ):
                continue  # 日内开仓只接受已接入闭环的策略
            candidates.append(s)
        accepted = self._score_and_gate(candidates, cfg, now_ms=now_ms)
        for sym in active.intersection(quotes):
            raw = quotes[sym]
            price = _safe_float(raw.get("now") or raw.get("price"))
            if not price or price <= 0:
                continue
            try:
                item = self.book.check(sym, now_ms, self._intraday.list_today(sym))
            except OSError:
                logger.exception("分时成交状态写入失败 %s", sym)
                continue
            if not item:
                continue
            order = Replay(**item["order"])
            buy = item["side"] == "buy"
            net, _ = net_at(sym, order, item["price"], buy, price)
            prev = _safe_float(raw.get("close")) or price
            label = "S 卖回" if buy else "B 回补"
            entry = vw.local(sym, item["signal_ms"]).strftime("%H:%M")
            exit_signal = TSignal(
                symbol=sym, name=raw.get("name") or sym, ts_ms=now_ms, kind=item["kind"],
                price=price, prev_close=prev, change_pct=(price / prev - 1) * 100,
                severity="high", side="sell" if buy else "buy", phase="exit", score=100,
                detail=(f"{label} · {item['reason']} · 关联 {entry} 成交价 {item['price']:.4f}"
                        f" × {order.qty} · 按现价估算净额 {net:+.2f}（未计滑点）· 待确认"),
            )
            self._store.append(exit_signal)
            accepted.append(exit_signal)
        return accepted

    def replay_gate(self, symbol, bars):
        """独立的日内闸门。只在有候选时补入已结束的 OHLC 与当前首价。"""
        runtime = _TSignalRuntime(IntradayKlineStore())
        cursor = 0

        def allow(d, idx):
            nonlocal cursor
            current = bars[idx]
            for j in range(cursor, idx):
                b = bars.get(j)
                if b:
                    for field_name in ("h", "l", "c"):
                        runtime.intraday.append(symbol, b["ts_ms"], b[field_name], b["volume"], persist=False)
            cursor = idx
            ts = current["first_ts"]
            price = current["o"]
            prev = current["prev_close"]
            if not prev or prev <= 0:
                return False
            runtime.intraday.append(symbol, ts, price, current["first_volume"], persist=False)
            # 分钟策略只在跨分钟首轮产生候选。中间轮次解除 active，保留冷却时间。
            runtime.gate.sweep(set())
            signal = TSignal(
                symbol=symbol, kind=d.kind, side=d.side, name="", ts_ms=ts,
                price=price, prev_close=prev, change_pct=(price / prev - 1) * 100,
                score=75 + 5 * len(d.evidence), detail="", severity="medium",
            )
            return bool(self._score_and_gate([signal], DEFAULT_CONFIG, ts, preview=runtime))

        return allow

    def _score_and_gate(
        self,
        signals: list[TSignal],
        cfg: dict[str, Any],
        now_ms: int | None = None,
        source: str = "real",
        preview: _TSignalRuntime | None = None,
    ) -> list[TSignal]:
        """共振打分 + 边沿触发的推送闸门。

        共振聚合 (按 symbol+side 分组):
          total = 最高分候选 + 0.35 × 其余候选分 (0-100 封顶);
          total >= signal_score_threshold 才推送 (阈值处单策略 60 分恰好可推,
          弱信号被抑制; 多策略同向共振时总分放大 — 信号数量减半、质量上升)。

        边沿闸门:
          - 条件由无到有 → 推 1 次 (fire)
          - 条件持续 → 静默；仅涨跌幅偏离跨新档 (|涨跌幅| 再深一个阈值) 重报
          - 条件解除 → 静默复位，不推送
          - cooldown_seconds 配置继续作为防抖间隔 (再放行最小间隔)
          - 传 day: 跨交易日自动复位, 今日首报不再被昨日残留状态吞掉

        自适应降权: 候选打分先乘 OutcomeTracker.weight (胜率过低的标的×策略组合静默化)。
        """
        # mock 回放加速时虚拟时间跳跃很快; 冷却/间隔/预算必须用传入的
        # 行情时间戳, 否则挂钟只走了几秒, 后续信号会被 90s/180s 冷却吞掉。
        ref_ms = int(now_ms) if now_ms is not None else int(time.time() * 1000)
        scfg_cache: dict[str, dict[str, Any]] = {}

        def scfg_for(sym: str) -> dict[str, Any]:
            sc = scfg_cache.get(sym)
            if sc is None:
                sc = resolve_symbol_config(cfg, sym)
                scfg_cache[sym] = sc
            return sc

        # 胜率反馈: 低胜率 (标的,策略) 组合自动降权
        for s in signals:
            s.score = round(_clamp(s.score * self._outcomes.weight(s.symbol, s.kind)), 1)

        # 按 (symbol, side) 聚合共振
        groups: dict[tuple[str, str], list[TSignal]] = {}
        for s in signals:
            groups.setdefault((s.symbol, s.side), []).append(s)
        aggregated: list[TSignal] = []
        for (sym, side), group in groups.items():
            # 同分时按 kind 稳定排序: 避免 top.kind 在多个饱和策略间来回切换,
            # 导致闸门 key 变化被 sweep 后反复重报同一档信号。
            # 均值回归类内部高度相关 (RSI/布林/VWAP/网格同时超卖), 只留最高分
            # 一条参与共振, 避免同向叠加把分数吹满、越跌信号越密。
            non_mr = [c for c in group if c.kind not in MEAN_REVERT_KINDS]
            mr = sorted(
                (c for c in group if c.kind in MEAN_REVERT_KINDS),
                key=lambda c: (-c.score, c.kind),
            )[:1]
            ranked = sorted(non_mr + mr, key=lambda c: (-c.score, c.kind))
            top = ranked[0]
            total = round(_clamp(top.score + 0.35 * sum(c.score for c in ranked[1:])), 1)
            score_th = float(scfg_for(sym).get("signal_score_threshold", 60))
            if score_th > 0 and total < score_th:
                continue
            detail = "；".join(c.detail for c in ranked[:2])
            # 恶化档位取最高分候选的档位 (深一档 → 升级重报)
            gate_level = max(c.gate_level for c in ranked)
            aggregated.append(TSignal(
                kind=top.kind,
                symbol=sym,
                name=top.name,
                ts_ms=top.ts_ms,
                price=top.price,
                prev_close=top.prev_close,
                change_pct=top.change_pct,
                detail=detail,
                severity="high" if total >= 80 else KIND_SEVERITY.get(top.kind, "medium"),
                source=top.source, phase=top.phase, proposal=top.proposal,
                side=side,
                score=total,
                kinds=[c.kind for c in ranked],
                gate_level=gate_level,
                daily_regime=top.daily_regime,
                daily_hint=top.daily_hint,
            ))

        # 边沿闸门 (替代纯时间冷却) + 落盘 + 胜率登记
        # 同标的跨方向最小间隔 + 日预算: 闸门 key 是 (symbol,kind,side),
        # 买卖两向互不设防 — 震荡行情会几分钟内买卖来回打脸, 高频信号
        # 也覆盖不了做 T 成本, 在闸门前按标的维度再过滤一层
        now_t = ref_ms / 1000.0
        runtime = preview or self._runtime(source)
        gate = runtime.gate
        last_symbol_fire = runtime.last_symbol_fire
        symbol_day_budget = runtime.symbol_day_budget
        last_side_signal = runtime.last_side_signal
        # 已在闸门 active 里的 key 是「条件持续/恶化升级」的重报, 不算打脸,
        # 跳过间隔检查 (升级本身有档位门槛, 自限频); 只挡新条件的翻转
        active_keys = set(gate.snapshot()["active"].keys())
        # 预算计数带日期前缀, 顺手清理过期日, 避免长期运行内存缓慢增长
        for bkey in list(symbol_day_budget):
            if not bkey.startswith(str(trade_date_of_ms(ref_ms, bkey.partition("|")[2]))):
                symbol_day_budget.pop(bkey, None)
        gated: list[TSignal] = []
        for s in aggregated:
            day = str(trade_date_of_ms(ref_ms, s.symbol))
            scfg = scfg_for(s.symbol)
            min_interval = max(0, int(scfg.get("min_symbol_interval_sec") or 0))
            key = (s.symbol, s.kind, s.side)
            # 同/反向波段滞回: 同向需再顺向走出一个波段; 反向需顺新方向
            # 走出足够幅度, 或新信号分数明显更高; 同一轮/跨日不约束。
            last_sig = last_side_signal.get(s.symbol)
            if (
                last_sig is not None
                and last_sig.side in ("buy", "sell")
                and last_sig.ts_ms < s.ts_ms
                and last_sig.price > 0
                and str(trade_date_of_ms(last_sig.ts_ms, s.symbol)) == day
            ):
                move_pct = (s.price - last_sig.price) / last_sig.price * 100.0
                if last_sig.side != s.side:
                    reverse_pct = min(
                        REVERSE_FLIP_MIN_PCT, self._swing_min_pct(s.symbol, runtime.evaluator)
                    )
                    favorable = (
                        (s.side == "sell" and move_pct >= reverse_pct)
                        or (s.side == "buy" and move_pct <= -reverse_pct)
                    )
                    if not favorable and s.score < last_sig.score + REVERSE_FLIP_SCORE_MARGIN:
                        continue
                else:
                    swing_pct = self._swing_min_pct(s.symbol, runtime.evaluator)
                    favorable = (
                        (s.side == "sell" and move_pct >= swing_pct)
                        or (s.side == "buy" and move_pct <= -swing_pct)
                    )
                    if not favorable:
                        continue
            if min_interval > 0 and key not in active_keys:
                last = last_symbol_fire.get(s.symbol)
                # 虚拟时间回退到上一轮更早时刻时不视为冷却中 (跨日/重放)
                if last is not None and now_t >= last and now_t - last < min_interval:
                    continue
            gated.append(s)

        # 只要候选仍成立就计入 seen (即使被间隔/预算暂时拦截), 避免条件
        # 未解除却被 sweep 清掉 active, 导致下一轮同档重复 fire
        seen: set[tuple[str, str, str]] = {
            (s.symbol, s.kind, s.side) for s in aggregated
        }
        accepted: list[TSignal] = []
        snapshot = gate.snapshot()
        if preview is None:
            self._pending_rollback = (runtime, snapshot, 0)
        for s in gated:
            day = str(trade_date_of_ms(ref_ms, s.symbol))
            scfg = scfg_for(s.symbol)
            # 逐条放行前取最新计数，同一批次的买卖候选不能共用最后一条额度。
            cap, _, _ = signal_budget(s.symbol, ref_ms, scfg.get("max_daily_signals_per_symbol", -1))
            if cap and symbol_day_budget.get(f"{day}|{s.symbol}", 0) >= cap:
                continue
            cooldown = int(scfg.get("cooldown_seconds", 60))
            threshold = float(scfg.get("price_change_pct_threshold") or 0.0)
            key = (s.symbol, s.kind, s.side)
            # 档位: 涨跌幅用自身阈值换算; vwap/rsi 等由候选自带 gate_level
            # (持续深跌每深一档 → 升级重报, 支持分批小仓位 BS)
            if s.kind == KIND_PRICE and threshold > 0:
                level = int(abs(s.change_pct) / threshold)
            else:
                level = s.gate_level
            if gate.feed(key, True, level=level, now=now_t, min_refire_sec=cooldown, day=day):
                accepted.append(s)
                if s.side in ("buy", "sell"):
                    last_side_signal[s.symbol] = s
                last_symbol_fire[s.symbol] = now_t
                symbol_day_budget[f"{day}|{s.symbol}"] = (
                    symbol_day_budget.get(f"{day}|{s.symbol}", 0) + 1
                )
                if preview is not None:
                    continue
                # 先落闸门状态再写信号记录: 即便写盘后立刻触发重启, 恢复的状态
                # 也能阻止同一档位在下一轮重复 fire
                if source == "real":
                    self._persist_real_runtime_state()
                self._store.append(s)
                if source == "real":
                    self._outcomes.track(s.to_dict())
        # 本轮未出现的 (symbol, kind, side) 视为条件解除 → 静默复位
        gate.sweep(seen)
        if preview is not None:
            return accepted
        if source == "real":
            self._persist_real_runtime_state()
        self._pending_rollback = (runtime, snapshot, list(accepted)) if accepted else None
        return accepted

    def _swing_min_pct(
        self, symbol: str, evaluator: SignalEvaluator | None = None
    ) -> float:
        """同向波段阈值: 0.8×近20分钟平均振幅, 限制在 [floor, cap], 缺数据回退固定值。"""
        bars = (evaluator or self._evaluator)._bars(symbol)
        if len(bars) >= 3:
            rngs: list[float] = []
            for b in bars[-20:]:
                h = _safe_float(b.get("h"))
                lo = _safe_float(b.get("l"))
                c = _safe_float(b.get("c"))
                if h is not None and lo is not None and c is not None and c > 0:
                    rngs.append((h - lo) / c * 100.0)
            if rngs:
                atr_pct = sum(rngs) / len(rngs)
                return max(
                    SWING_MIN_PCT_FLOOR,
                    min(SWING_MIN_PCT_CAP, SWING_ATR_MULT * atr_pct),
                )
        return SWING_FALLBACK_PCT

    @staticmethod
    def _pushworthy(s: TSignal) -> bool:
        """高置信信号才推送: 分数达标或多策略共振; 其余仅落记录。"""
        return s.score >= HIGH_CONFIDENCE_SCORE or len(s.kinds) >= 2

    def _select_push_signals(
        self, accepted: list[TSignal], cfg: dict[str, Any]
    ) -> list[TSignal]:
        """本轮可推送信号: 先过高置信门槛, 再按标的解析飞书开关 (单票覆盖全局)。"""
        out: list[TSignal] = []
        for s in accepted:
            if not self._pushworthy(s):
                continue
            scfg = resolve_symbol_config(cfg, s.symbol)
            if not bool(scfg.get("auto_push_to_feishu", True)):
                continue
            out.append(s)
        return out

    def _on_push_fail(self, group: list[TSignal]) -> None:
        """飞书推送失败回调: 恢复闸门快照, 条件保持成立时下一轮会重新放行。

        说明: 信号记录保留 (确实触发过, 不删库); 回滚只针对闸门, 避免
        「闸门已置位但用户永远收不到通知」的单边丢失。
        竞态: 若失败回调晚于下一轮放行, restore 会覆盖新状态 — 概率低
        (推送超时远小于轮询间隔), 且后果仅是多推一次, 可接受。
        """
        if group and all(s.phase == "exit" for s in group):
            return
        pending = self._pending_rollback
        if pending is None:
            return
        runtime, snapshot, accepted = pending
        if not accepted:
            return
        runtime.gate.restore(snapshot)
        # 跨方向间隔 + 日预算也要同步撤销: 否则回滚后的重试会被
        # 刚登记的 last_symbol_fire 挡住 min_interval 秒, 等于白回滚
        for s in accepted:
            if runtime.last_symbol_fire.get(s.symbol) is not None:
                runtime.last_symbol_fire.pop(s.symbol, None)
            # 回滚日期与放行时同一口径 (虚拟时间交易的预算 key 不能按挂钟回滚)
            day = str(trade_date_of_ms(s.ts_ms, s.symbol))
            bkey = f"{day}|{s.symbol}"
            if bkey in runtime.symbol_day_budget:
                runtime.symbol_day_budget[bkey] -= 1
                if runtime.symbol_day_budget[bkey] <= 0:
                    runtime.symbol_day_budget.pop(bkey, None)
        self._pending_rollback = None
        if runtime is self._real:
            self._persist_real_runtime_state()
        logger.warning(
            "t-signal: 飞书推送失败, 已回滚闸门快照 (%d 条信号), 下一轮条件仍成立时将重推",
            len(accepted),
        )


# ── 模块单例 ─────────────────────────────────────────────────────
POLLER = TSignalPoller()


# ================================================================
# FastAPI 路由 (L2 扩展点: include_router)
# ================================================================

router = APIRouter(prefix="/api/custom/t-signal", tags=["custom-t-signal"])


@router.get("/status")
def get_status() -> dict[str, Any]:
    """运行状态: 是否在跑、轮询间隔、最近拉取时间、今日信号数等。"""
    return POLLER.status()


@router.post("/start")
def post_start() -> dict[str, Any]:
    """启动兜底自轮询; 统一行情 position_t 开关开启时 409 (双链路互斥)。"""
    # 双链路互斥: 调度器已接管时拒绝手动自轮询, 否则同标的重复请求外部行情源
    try:
        if fr_config.get_module_enabled("position_t"):
            raise HTTPException(
                status_code=409,
                detail="统一行情调度器已接管持仓 T (模块开关已开启), 无需手动启动自轮询; "
                       "如需兜底自轮询, 请先在「A 股免费实时行情」设置中关闭持仓 T 开关",
            )
    except HTTPException:
        raise
    except Exception:
        pass  # fr_config 不可用时放行 (兜底路径本就为调度器不可用而设计)
    try:
        return POLLER.start()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.post("/stop")
def post_stop() -> dict[str, Any]:
    """停止后台轮询 (保留 cooldown + 历史 + 持仓 T 列表)。"""
    return POLLER.stop()


@router.get("/config")
def get_config() -> dict[str, Any]:
    """当前配置 (含默认值)。"""
    return load_config()


@router.put("/config")
def put_config(payload: dict[str, Any]) -> dict[str, Any]:
    """更新配置, 返回更新后的完整配置。未知字段被丢弃, 非法值 400。"""
    try:
        cleaned = save_config(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return cleaned


@router.post("/config/reset")
def post_reset_config() -> dict[str, Any]:
    """一键恢复默认配置 (含清空单票覆盖)。"""
    return reset_config()


def _day_of_ts(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _signal_ref_dt() -> datetime:
    """信号「今日」判断的参考时刻。

    mock 运行中取虚拟时钟最后 tick 时刻（回放历史日时不按挂钟过滤）；
    其余情况取真实当前时间（北京时间 aware）。
    """
    try:
        from app.custom import free_realtime_ext

        with free_realtime_ext._test_state["lock"]:
            state = free_realtime_ext._test_state
            if state.get("mock_running"):
                last_ms = float(state.get("last_tick_ms") or 0.0)
                if last_ms > 0:
                    return datetime.fromtimestamp(last_ms / 1000, tz=CN_TZ)
                cfg = dict(state.get("config") or {})
                if str(cfg.get("mode") or "random") == "real":
                    replay_date = str(cfg.get("replay_date") or "").strip()
                    if replay_date:
                        try:
                            d = datetime.strptime(replay_date, "%Y-%m-%d")
                            return d.replace(hour=23, minute=59, tzinfo=CN_TZ)
                        except ValueError:
                            pass
    except Exception:
        pass
    return datetime.now(CN_TZ)


def _signal_session_day(symbol: str | None = None) -> str:
    """当前信号展示所属交易日 (YYYY-MM-DD)。

    按标的所属市场口径：美股美东 04:00 日界（盘中跨北京午夜仍属同一交易日），
    A 股/港股为北京自然日。mock 回放运行中时按虚拟时钟参考时刻换算，
    这样回放 18 号时 ?today=1 返回 18 号信号，不会被挂钟 21 号过滤成空。
    """
    return current_trade_date(symbol, _signal_ref_dt()).isoformat()


def _signal_in_today(item: dict[str, Any]) -> bool:
    """信号是否属于其所属市场的当前交易日。"""
    try:
        ts = int(item.get("ts_ms") or 0)
    except (TypeError, ValueError):
        return False
    if ts <= 0:
        return False
    sym = str(item.get("symbol") or "")
    ref = _signal_ref_dt()
    return trade_date_of_ms(ts, sym) == current_trade_date(sym, ref)


@router.get("/recent")
def get_recent(
    limit: int = 50,
    symbol: str | None = None,
    today: int = 0,
    source: str | None = None,
) -> dict[str, Any]:
    """最近 N 条信号, 时间倒序。可选 ?symbol= 过滤单票, ?today=1 仅当日, ?source=real|mock。

    前端按当日轮询展示, 传 today=1 可把过滤下推到服务端, 省去拉全量历史。
    source 用于隔离真实行情与测试页 mock 回放信号, 避免 mock 信号价格叠加到真实分时图。
    """
    items = POLLER.signal_store().list_recent(min(limit, 500))
    if symbol:
        sym = symbol.strip().upper()
        items = [it for it in items if str(it.get("symbol") or "").upper() == sym]
    if source:
        src = source.strip().lower()
        items = [it for it in items if str(it.get("source") or "real").lower() == src]
    if today:
        # 按每条信号所属市场的交易日过滤（美股 ET 04:00 日界）：
        # 北京自然日会把美东前一交易日盘中(北京次日凌晨)的信号错算成今日
        items = [it for it in items if _signal_in_today(it)]
    if today and not symbol and source in ("real", "mock"):
        result = {"items": items, "count": len(items), "budgets": POLLER.budget_status(source)}
        if source == "real":
            risk = Risk.model_validate(load_config()["risk"])
            now = int(time.time() * 1000)
            result.update(cycles=POLLER.book.snapshot(), cycle_error=POLLER.book.error,
                          iopv=POLLER.book.refs.snapshot(now),
                          risk_status=POLLER.book.status(risk, now),
                          us_risk_status=POLLER.book.status(risk, now, "AAPL.US"))
        return result
    return {"items": items, "count": len(items)}


@router.get("/stats")
def get_stats(days: int = 5) -> dict[str, Any]:
    """策略胜率统计: 近 N 天各 (标的, 策略) 命中率与平均 +15 分钟前向收益。

    hit 定义: 信号后 +15 分钟价格变动方向与 side 一致且幅度 >= 0.3%。
    无方向信号 (量比) 不计入; damped=True 表示该组合已被自动降权。
    """
    days = min(max(days, 1), 30)
    items = POLLER.outcomes().stats(days=days)
    return {"days": days, "items": items, "count": len(items)}


# ── 多股同列组合 (后端持久化) ─────────────────────────────────


@router.get("/grid-presets")
def get_grid_presets() -> dict[str, Any]:
    """多股同列已保存组合: 别名 + 行列 + 置顶选股 + 顺序 + 当前激活 id。"""
    return GridPresetStore().get_state()


@router.put("/grid-presets")
def put_grid_presets(payload: dict[str, Any]) -> dict[str, Any]:
    """整包保存组合 (原子替换); 非法结构返回 400。"""
    try:
        return GridPresetStore().put_state(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ── 持仓 T 列表 CRUD ──────────────────────────────────────────


@router.get("/positions")
def list_positions() -> dict[str, Any]:
    """持仓 T 列表 (含 enabled 状态)。"""
    items = POLLER.positions().list_all()
    return {"items": items, "count": len(items)}


@router.post("/positions")
def add_position(payload: dict[str, Any]) -> dict[str, Any]:
    """添加持仓 T 标的: {"symbol": "300308.SZ", "name": "中际旭创"?}。

    重复 symbol 直接返回现有条目 (幂等); 不支持的市场返回 400。
    """
    symbol = str(payload.get("symbol") or "").strip()
    name = payload.get("name")
    name = str(name).strip() if isinstance(name, str) and name.strip() else None
    try:
        entry = POLLER.positions().add(symbol, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return entry


@router.post("/positions/reorder")
def reorder_positions(payload: dict[str, Any]) -> dict[str, Any]:
    """按前端拖拽结果重排持仓 T 列表并持久化: {"symbols": ["...", "..."]}。"""
    symbols = payload.get("symbols")
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        raise HTTPException(status_code=400, detail="symbols 必须是字符串数组")
    try:
        items = POLLER.positions().reorder(symbols)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"items": items, "count": len(items)}


@router.delete("/positions/{symbol}")
def remove_position(symbol: str) -> dict[str, Any]:
    """移除持仓 T 标的。"""
    ok = POLLER.positions().remove(symbol)
    if not ok:
        raise HTTPException(status_code=404, detail=f"持仓 T 中不存在: {symbol}")
    return {"ok": True, "symbol": symbol.strip().upper()}


@router.put("/positions/{symbol}")
def update_position(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    """更新单只标的 enabled 状态: {"enabled": true|false}。"""
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled 必须是 bool")
    entry = POLLER.positions().set_enabled(symbol, enabled)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"持仓 T 中不存在: {symbol}")
    return entry


@router.put("/positions/{symbol}/config")
def put_position_config(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    """设置/清除单标的配置覆盖 (字段优先于全局, 传 {} 清除覆盖恢复跟随全局)。

    可覆盖字段见 PER_SYMBOL_CONFIG_KEYS (阈值/策略/评分阈值/冷却/间隔/预算/
    regime_filter/session_weight/auto_push_to_feishu); 返回保存后的完整配置。
    """
    sym = symbol.strip().upper()
    if POLLER.positions().get(sym) is None:
        raise HTTPException(status_code=404, detail=f"持仓 T 中不存在: {sym}")
    cfg = load_config()
    overrides = dict(cfg.get("symbol_overrides") or {})
    try:
        cleaned = _validate_symbol_overrides({sym: payload})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if cleaned:
        overrides[sym] = cleaned[sym]
    else:
        overrides.pop(sym, None)
    cfg["symbol_overrides"] = overrides
    try:
        return save_config(cfg)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/positions/{symbol}/daily-regime")
def get_position_daily_regime(symbol: str) -> dict[str, Any]:
    """单票日线定调: 当前行情性质与更适合的盘中操作方向。"""
    sym = symbol.strip().upper()
    day = _signal_session_day(sym)
    try:
        as_of: str | date = date.fromisoformat(day)
    except ValueError:
        as_of = datetime.now().date()
    return daily_regime_for_symbol(sym, as_of, repo=_get_repo_from_app())


@router.post("/positions/{symbol}/iopv")
def record_iopv(symbol: str, payload: Reference) -> dict[str, Any]:
    sym = symbol.strip().upper()
    if sym not in POLLER.positions().list_enabled_symbols():
        raise HTTPException(status_code=400, detail="请先启用监控")
    try:
        return POLLER.book.refs.add(sym, payload, int(time.time() * 1000))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/positions/{symbol}/cycle")
def register_cycle(symbol: str, payload: Registration) -> dict[str, Any]:
    sym = symbol.strip().upper()
    signal = None
    if payload.action == "open":
        if sym not in POLLER.positions().list_enabled_symbols() or not load_config()["managed_vwap"]:
            raise HTTPException(status_code=400, detail="请先启用标的和闭环管理")
        signal = next((s for s in POLLER.signal_store().list_recent(300)
                       if s["symbol"] == sym and s["ts_ms"] == payload.signal_ms
                       and s.get("phase") == "open" and s.get("source") == "real"), None)
        if not signal:
            raise HTTPException(status_code=400, detail="未找到真实开仓信号")
    try:
        bars = POLLER.intraday().list_today(sym) if signal else ()
        sc = resolve_symbol_config(load_config(), sym)
        if signal and payload.order:
            hint = signal.get("proposal") or {}
            if hint and (hint["mode"] != sc["trade_mode"] or hint["asset"] != payload.order.asset
                         or (sym.endswith(".HK") and hint["lot"] != payload.order.lot)):
                raise ValueError("模式、品种或手数已变化，请核对单票配置并等待新信号")
            payload.order.cross_border = sc.get("cross_border", False)
        return POLLER.book.register(sym, payload, int(time.time() * 1000), signal, bars,
                                    Risk.model_validate(sc["risk"]), sc["trade_mode"])
    except OSError as exc:
        raise HTTPException(status_code=503, detail="成交状态保存失败，请检查存储权限") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/positions/{symbol}/vwap-replay")
def replay_position(symbol: str, payload: Replay) -> dict[str, Any]:
    from app.services.free_realtime.scheduler import FreeRealtimeScheduler

    sym = symbol.strip().upper()
    if not re.fullmatch(r"(?:[0-9]{6}\.(?:SH|SZ|BJ)|[0-9]{5}\.HK|[A-Z][A-Z0-9.-]{0,14}\.US)", sym):
        raise HTTPException(status_code=400, detail="无效的回测标的")
    try:
        return replay(FreeRealtimeScheduler.get_instance().store(), sym, payload, POLLER.replay_gate, POLLER.book.refs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/positions/{symbol}/intraday")
def get_position_intraday(symbol: str) -> dict[str, Any]:
    """单票当日内分钟 bar (来自 IntradayKlineStore, 当日数据)。

    数据粒度: 1 分钟一根 bar (同一分钟内多次拉取合并为 OHLC);
    字段 o/h/l/c 为分钟开高低收, v 为分钟成交量 (累计量差分, 渐进近似)。
    """
    sym = symbol.strip().upper()
    bars = POLLER.intraday().list_today(sym)
    return {"symbol": sym, "bars": bars, "count": len(bars)}


@router.get("/positions/{symbol}/signals")
def get_position_signals(symbol: str, limit: int = 100) -> dict[str, Any]:
    """单票当日信号历史 (来自 SignalStore 进程内队列, 当日数据)。"""
    items = POLLER.signal_store().list_recent(limit=500)
    sym = symbol.strip().upper()
    items = [it for it in items if str(it.get("symbol") or "").upper() == sym]
    return {"symbol": sym, "items": items, "count": len(items)}


# ================================================================
# 扩展注册 (L2 标准入口)
# ================================================================

EXTENSION_ID = "easyquotation.t_signal"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


def setup(registrar: BackendExtensionRegistrar) -> None:
    """L2 扩展注册: 仅挂载 API 路由。"""
    registrar.include_router(router)


def startup(context: ExtensionContext) -> None:
    """可选启动钩子: 接入免费实时行情统一调度器。

    持仓T 仅由统一行情驱动（real 主调度器 + mock 测试页循环），
    原 easyquotation 自轮询回退路径已移除；未开启统一行情模块时
    持仓T 页面会提示先开启。
    """
    del context  # 未使用, 仅签名要求
    try:
        from app.services.free_realtime import config as fr_config
        from app.services.free_realtime import scheduler as fr_scheduler

        # 无条件注册回调与采集器，开关在运行时判断：
        # 此前仅在启动时两开关同时开启才注册，用户后开开关（或后启用持仓T标的）
        # 会导致调度器/测试页 mock 循环永远收不到本模块标的，分时图无数据。
        fr_scheduler.FreeRealtimeScheduler.register_module_callback(
            POLLER.on_realtime_df
        )
        scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()

        def _position_t_collector() -> list[str]:
            # 运行时校验：仅看模块开关，不看全局开关。
            # 全局开关只约束 real 调度器主循环（_tick 自查）；mock 测试页循环
            # 设计上绕过全局开关，若 collector 也卡全局开关，持仓T标的会被漏掉。
            if not fr_config.get_module_enabled("position_t"):
                return []
            return list(POLLER.positions().list_enabled_symbols())

        scheduler.register_collector(_position_t_collector)
        logger.info("t_signal attached to free_realtime scheduler")
    except Exception as e:
        logger.warning("t_signal attach to free_realtime failed: %s", e)


# ================================================================
# 韩国综合指数 (KOSPI) 分时 — 分时决策页参考走势
# ================================================================
# 数据源：东方财富 trends2 (secid=100.KS11)，返回北京时间 08:00-14:30 的分钟走势
# （KST 09:00-15:30，无午休），正好覆盖 A 股 09:30-14:30，可用来对照顶底。
# 不接入免费实时调度器（调度器只采集持仓/自选/超买超卖标的，且该指数不需要落盘），
# 页面按需拉取 + 15 秒内存缓存即可；休市时返回最近一个交易日完整走势。
_KOSPI_SECID = "100.KS11"
_KOSPI_TTL_SEC = 15.0
_kospi_cache: dict[str, Any] = {"ts": 0.0, "payload": None}
_kospi_lock = threading.Lock()


def _parse_kospi_trends(payload: Any) -> dict[str, Any]:
    """解析东财 trends2 响应 → 前端图表行。纯函数，便于离线测试。"""
    if not isinstance(payload, dict):
        raise ValueError("kospi payload is not an object")
    data = payload.get("data") or {}
    trends = data.get("trends") or []
    if not isinstance(trends, list) or not trends:
        raise ValueError("kospi trends empty")
    prev_close = float(data.get("preClose") or data.get("prePrice") or 0.0)
    rows: list[dict[str, Any]] = []
    last_date = ""
    for line in trends:
        parts = str(line).split(",")
        if len(parts) < 8:
            continue
        try:
            dt = datetime.strptime(parts[0], "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
            close = float(parts[2])
        except (ValueError, TypeError):
            continue
        if close <= 0:
            continue
        try:
            avg_price = float(parts[7])
        except (ValueError, TypeError):
            avg_price = 0.0
        last_date = dt.date().isoformat()
        rows.append(
            {
                "time": dt.strftime("%H:%M"),
                "ts_ms": int(dt.timestamp() * 1000),
                "price": round(close, 2),
                "avg_price": round(avg_price if avg_price > 0 else close, 2),
                "high": round(float(parts[3]), 2),
                "low": round(float(parts[4]), 2),
                "volume": float(parts[5] or 0.0),
            }
        )
    if not rows:
        raise ValueError("kospi trends produced no rows")
    latest = rows[-1]["price"]
    if prev_close <= 0:
        prev_close = latest
    highs = [r["high"] for r in rows if r["high"] > 0]
    lows = [r["low"] for r in rows if r["low"] > 0]
    change_pct = (latest - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
    return {
        "symbol": "KS11",
        "name": str(data.get("name") or "韩国KOSPI"),
        "date": last_date,
        "prev_close": round(prev_close, 2),
        "latest": latest,
        "high": max(highs) if highs else latest,
        "low": min(lows) if lows else latest,
        "avg_price": rows[-1]["avg_price"],
        "change_pct": round(change_pct, 2),
        "rows": rows,
        "count": len(rows),
    }


def _fetch_kospi_naver() -> dict[str, Any]:
    """Naver 金融 KOSPI 分钟走势（主源）。时间口径 KST，输出统一转成北京时间。"""
    from zoneinfo import ZoneInfo

    import httpx

    kst = ZoneInfo("Asia/Seoul")
    now_kst = datetime.now(kst)
    today_kst = now_kst.date()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        ),
        "Referer": "https://m.stock.naver.com/",
    }
    with httpx.Client(timeout=8.0, headers=headers) as client:
        daily_resp = client.get(
            "https://m.stock.naver.com/api/index/KOSPI/price",
            params={"pageSize": "5", "page": "1"},
        )
        daily_resp.raise_for_status()
        daily = daily_resp.json()
        if not isinstance(daily, list) or not daily:
            raise ValueError("naver kospi daily empty")

        def _num(raw: Any) -> float:
            try:
                return float(str(raw).replace(",", ""))
            except (TypeError, ValueError):
                return 0.0

        def _load_minutes(day: str) -> list[dict[str, Any]]:
            ymd = day.replace("-", "")
            resp = client.get(
                "https://api.stock.naver.com/chart/domestic/index/KOSPI/minute",
                params={
                    "startDateTime": f"{ymd}0900",
                    "endDateTime": f"{ymd}1531",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return []
            return [
                x
                for x in data
                if isinstance(x, dict)
                and _num(x.get("currentPrice")) > 0
                and str(x.get("localDateTime") or "")[:8] == ymd
            ]

        chosen_day = ""
        raw_rows: list[dict[str, Any]] = []
        prev_close = 0.0
        for i, item in enumerate(daily[:3]):
            day = str(item.get("localTradedAt") or "")
            if not day:
                continue
            rows_try = _load_minutes(day)
            if not rows_try:
                continue
            chosen_day = day
            raw_rows = rows_try
            if i + 1 < len(daily):
                prev_close = _num(daily[i + 1].get("closePrice"))
            if prev_close <= 0:
                prev_close = _num(item.get("closePrice")) - _num(
                    item.get("compareToPreviousClosePrice")
                )
            break
        if not raw_rows:
            raise ValueError("naver kospi minute empty")

    rows: list[dict[str, Any]] = []
    cum_pv = 0.0
    cum_v = 0.0
    cum_p = 0.0
    for x in raw_rows:
        raw_dt = str(x.get("localDateTime") or "")
        try:
            dt_kst = datetime.strptime(raw_dt, "%Y%m%d%H%M%S").replace(tzinfo=kst)
        except ValueError:
            continue
        dt_cn = dt_kst.astimezone(CN_TZ)
        # 收盘集合竞价后多出的 14:31 重复收盘价不入图（KOSPI 14:30 北京收盘）
        if (dt_cn.hour, dt_cn.minute) > (14, 30):
            continue
        price = _num(x.get("currentPrice"))
        vol = _num(x.get("accumulatedTradingVolume"))
        high = _num(x.get("highPrice")) or price
        low = _num(x.get("lowPrice")) or price
        cum_p += price
        cum_pv += price * vol
        cum_v += vol
        # 东财口径的「均价」≈ 成交量加权累计均价；无成交量时退化为算术累计均价
        avg_price = (cum_pv / cum_v) if cum_v > 0 else (cum_p / (len(rows) + 1))
        rows.append(
            {
                "time": dt_cn.strftime("%H:%M"),
                "ts_ms": int(dt_cn.timestamp() * 1000),
                "price": round(price, 2),
                "avg_price": round(avg_price, 2),
                "high": round(high, 2),
                "low": round(low, 2),
                "volume": vol,
            }
        )
    if not rows:
        raise ValueError("naver kospi rows empty after parse")
    latest = rows[-1]["price"]
    if prev_close <= 0:
        prev_close = latest
    change_pct = (latest - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
    trading = (
        chosen_day == today_kst.isoformat()
        and now_kst.weekday() < 5
        and (9, 0) <= (now_kst.hour, now_kst.minute) <= (15, 30)
    )
    return {
        "symbol": "KS11",
        "name": "韩国KOSPI",
        "date": chosen_day,
        "prev_close": round(prev_close, 2),
        "latest": latest,
        "high": max(r["high"] for r in rows),
        "low": min(r["low"] for r in rows),
        "avg_price": rows[-1]["avg_price"],
        "change_pct": round(change_pct, 2),
        "rows": rows,
        "count": len(rows),
        "trading": trading,
        "fetched_at_ms": int(time.time() * 1000),
    }


def _fetch_kospi_eastmoney() -> dict[str, Any]:
    """东财 trends2（备用源；部分网络对 Python TLS 指纹不友好）。"""
    import httpx

    params = {
        "secid": _KOSPI_SECID,
        "ndays": "1",
        "iscr": "0",
        "iscca": "0",
        "fields1": "f1,f2,f3,f4,f5,f6,f7,f8",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
    }
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    with httpx.Client(timeout=8.0, headers=headers) as client:
        resp = client.get(
            "https://push2.eastmoney.com/api/qt/stock/trends2/get", params=params
        )
        resp.raise_for_status()
        out = _parse_kospi_trends(resp.json())
    now_bj = datetime.now(CN_TZ)
    out["trading"] = (
        now_bj.weekday() < 5
        and out["date"] == now_bj.date().isoformat()
        and (8, 0) <= (now_bj.hour, now_bj.minute) <= (14, 30)
    )
    out["fetched_at_ms"] = int(time.time() * 1000)
    return out


def _kospi_pivot_mark(
    rows: list[dict[str, Any]],
    idx: int,
    kind: str,
    confirm_price: float,
    prev_close: float,
    thr: float,
) -> dict[str, Any] | None:
    """构造一条 KOSPI 分时顶底标记。语义为「外盘顶底」而非买卖点：
    低点确认 → 外盘拉升（B）；高点确认 → 外盘下跌（S）。"""
    if idx < 0 or idx >= len(rows):
        return None
    row = rows[idx]
    price = float(row.get("price") or 0.0)
    confirm = float(confirm_price or 0.0)
    if price <= 0 or confirm <= 0:
        return None
    if kind == "bottom":
        move_pts = confirm - price
        side, signal = "buy", "外盘拉升"
        reason = f"外盘低点 {price:.2f}（{row.get('time')}），此后拉升 {move_pts / price * 100:.2f}%（+{move_pts:.1f} 点）"
    else:
        move_pts = price - confirm
        side, signal = "sell", "外盘下跌"
        reason = f"外盘高点 {price:.2f}（{row.get('time')}），此后回落 {move_pts / price * 100:.2f}%（-{move_pts:.1f} 点）"
    if move_pts <= 0:
        return None
    ratio = move_pts / thr if thr > 0 else 1.0
    score = int(max(55, min(96, round(56 + 20 * (ratio - 1)))))
    pct_from_prev = ((price - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
    return {
        "ts_ms": row.get("ts_ms"),
        "time": row.get("time"),
        "price": round(price, 2),
        "kind": kind,
        "side": side,
        "signal": signal,
        "move_pct": round(move_pts / price * 100, 2),
        "move_pts": round(move_pts, 2),
        "pct_from_prev": round(pct_from_prev, 2),
        "score": score,
        "reason": reason,
    }


def _detect_kospi_extrema(
    rows: list[dict[str, Any]],
    prev_close: float,
    finalize: bool = True,
) -> list[dict[str, Any]]:
    """KOSPI 分时顶底识别（ZigZag 摆动确认）。

    只有价格从极值反向走出阈值才确认该极值，避免盘中未走完的摆动来回漂移；
    阈值取「昨收 0.12%」与「当日可见振幅 22%」的较大值（下限 4 点），
    使得平静日不刷噪点、大波动日只标主要波段。收盘后 (finalize) 补记末端极值。
    """
    if len(rows) < 5:
        return []
    prices = [float(r.get("price") or 0.0) for r in rows]
    if any(p <= 0 for p in prices):
        return []
    base = prev_close if prev_close > 0 else prices[0]
    span = max(prices) - min(prices)
    thr = max(base * 0.0012, span * 0.22, 0.5)

    marks: list[dict[str, Any]] = []

    def push(idx: int, kind: str, confirm: float) -> None:
        mark = _kospi_pivot_mark(rows, idx, kind, confirm, base, thr)
        if mark is not None:
            marks.append(mark)

    direction = 0  # 1 = 跟踪高点(上升腿)；-1 = 跟踪低点(下降腿)；0 = 尚未定方向
    hi = lo = prices[0]
    hi_i = lo_i = 0
    for i in range(1, len(prices)):
        p = prices[i]
        if direction == 0:
            if p > hi:
                hi, hi_i = p, i
            if p < lo:
                lo, lo_i = p, i
            if hi - lo >= thr:
                if hi_i > lo_i:  # 低点在前 → 低点成立，进入上升腿
                    direction = 1
                    push(lo_i, "bottom", p)
                    hi, hi_i = p, i
                else:  # 高点在前 → 高点成立，进入下降腿
                    direction = -1
                    push(hi_i, "top", p)
                    lo, lo_i = p, i
        elif direction == 1:
            if p > hi:
                hi, hi_i = p, i
            elif hi - p >= thr:
                push(hi_i, "top", p)
                direction = -1
                lo, lo_i = p, i
        else:
            if p < lo:
                lo, lo_i = p, i
            elif p - lo >= thr:
                push(lo_i, "bottom", p)
                direction = 1
                hi, hi_i = p, i

    if finalize:
        last = prices[-1]
        if direction == 1 and hi - last >= thr * 0.5:
            push(hi_i, "top", last)
        elif direction == -1 and last - lo >= thr * 0.5:
            push(lo_i, "bottom", last)
    for idx_m, m in enumerate(marks):
        m["seq"] = idx_m + 1
    return marks


def _fetch_kospi_intraday() -> dict[str, Any]:
    try:
        payload = _fetch_kospi_naver()
    except Exception as naver_err:  # noqa: BLE001
        try:
            payload = _fetch_kospi_eastmoney()
        except Exception as em_err:  # noqa: BLE001
            raise RuntimeError(f"naver: {naver_err}; eastmoney: {em_err}") from em_err
    payload["marks"] = _detect_kospi_extrema(
        payload.get("rows") or [],
        float(payload.get("prev_close") or 0.0),
        finalize=not payload.get("trading", False),
    )
    return payload


@router.get("/kospi/intraday")
def get_kospi_intraday() -> dict[str, Any]:
    """韩国综合指数 (KOSPI) 当日分时走势（北京时间 08:00-14:30），15 秒缓存。"""
    now = time.time()
    with _kospi_lock:
        cached = _kospi_cache.get("payload")
        if cached is not None and now - float(_kospi_cache.get("ts") or 0.0) < _KOSPI_TTL_SEC:
            return cached
    try:
        payload = _fetch_kospi_intraday()
    except Exception as e:  # noqa: BLE001
        with _kospi_lock:
            stale = _kospi_cache.get("payload")
        if stale is not None:
            return stale
        raise HTTPException(status_code=502, detail=f"韩国KOSPI分时拉取失败: {e}") from e
    with _kospi_lock:
        _kospi_cache["ts"] = time.time()
        _kospi_cache["payload"] = payload
    return payload
