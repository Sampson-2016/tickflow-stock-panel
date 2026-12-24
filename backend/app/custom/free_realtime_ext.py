"""免费实时行情 L2 扩展 — 路由 + 启动钩子。

职责:
  - 提供 /api/free-realtime/* 配置、状态、单日分时查询端点
  - 提供 /api/free-realtime/test/* 测试页端点（mock 控制 + 循环查询 + 一键清空）
  - 启动时自动启动调度器（仅当全局开关开启且有源）

不重复实现持仓T/超买超卖/自选股业务；这三个模块各自实现自己的 store/CRUD，
仅通过 register_collector + register_module_callback 接入调度器。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtensionContext,
)
from app.markets import (
    CN_TZ,
    current_trade_date,
    is_symbol_trading_now,
    trade_date_of_ms,
)
from app.services.free_realtime import backfill as fr_backfill
from app.services.free_realtime import config as fr_config
from app.services.free_realtime import scheduler as fr_scheduler

logger = logging.getLogger(__name__)

EXTENSION_ID = "free_realtime.realtime"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

router = APIRouter(prefix="/api/free-realtime", tags=["free-realtime"])
test_router = APIRouter(prefix="/api/free-realtime/test", tags=["free-realtime-test"])


# ── 配置端点 ───────────────────────────────────────────────
class ConfigIn(BaseModel):
    enabled: bool | None = None
    interval_sec: int | None = None
    sources: list[str] | None = None
    trading_hours_only: bool | None = None
    retention_days: int | None = None
    overbought_pct: float | None = None
    oversold_pct: float | None = None
    push_ma_detail: bool | None = None
    modules: dict[str, bool] | None = None


@router.get("/config")
def get_config() -> dict:
    return fr_config.snapshot()


@router.put("/config")
def put_config(payload: ConfigIn) -> dict:
    try:
        if payload.enabled is not None:
            fr_config.set_global_enabled(payload.enabled)
        if payload.interval_sec is not None:
            fr_config.set_interval_sec(payload.interval_sec)
        if payload.sources is not None:
            fr_config.set_sources(payload.sources)
        if payload.trading_hours_only is not None:
            fr_config.set_trading_hours_only(payload.trading_hours_only)
        if payload.retention_days is not None:
            fr_config.set_retention_days(payload.retention_days)
        if payload.overbought_pct is not None or payload.oversold_pct is not None:
            if payload.overbought_pct is None or payload.oversold_pct is None:
                raise HTTPException(
                    status_code=400,
                    detail="overbought_pct 与 oversold_pct 必须成对传递",
                )
            fr_config.set_overbought_thresholds(payload.overbought_pct, payload.oversold_pct)
        if payload.push_ma_detail is not None:
            fr_config.set_push_ma_detail(payload.push_ma_detail)
        if payload.modules is not None:
            for mod, flag in payload.modules.items():
                fr_config.set_module_enabled(mod, flag)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return fr_config.snapshot()


@router.get("/status")
def get_status() -> dict:
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    return scheduler.status()


@router.post("/start")
def post_start() -> dict:
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    # 右上角「启动」按钮即全局开关的用户入口：自动置位 enabled，
    # 不再要求用户先到配置里勾选全局开关（否则按钮永远报"全局开关未开启"）。
    if not fr_config.get_global_enabled():
        fr_config.set_global_enabled(True)
    return scheduler.start()


@router.post("/stop")
def post_stop() -> dict:
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    result = scheduler.stop()
    # 停止时同步关掉全局开关，保持「按钮状态 = enabled 配置」一致，
    # 避免重启服务时 auto_start_if_enabled 又把调度器拉起来。
    if fr_config.get_global_enabled():
        fr_config.set_global_enabled(False)
    return result


@router.post("/prune")
def post_prune() -> dict:
    """手动触发清理（默认惰性）。"""
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    removed = scheduler.store().prune()
    return {"ok": True, "removed_dirs": removed}


# ── 分时查询 ───────────────────────────────────────────────
def _mock_replay_day() -> date | None:
    """mock 真实回放模式当前配置的回放交易日; 非回放返回 None。"""
    cfg = _test_state.get("config") or {}
    if str(cfg.get("mode") or "random") != "real":
        return None
    return _parse_date_param(cfg.get("replay_date"))


def _prefer_realtime_hk_source(sym: str, df: Any, kind: str) -> Any:
    """港股实时分时优先只用新浪：腾讯港股免费源约滞后 15 分钟，与新浪混写会锯齿。"""
    if kind != "real" or not sym.upper().endswith(".HK"):
        return df
    if df is None or df.is_empty() or "source" not in df.columns:
        return df
    import polars as pl

    pl_sina = df.filter(pl.col("source") == "sina")
    if pl_sina.is_empty():
        return df
    # 保留历史补全行(backfill): 港股盘中新加标的的早盘部分来自补全, 不能被新浪过滤掉
    return df.filter(pl.col("source").is_in(["sina", "backfill"]))


@router.get("/intraday/{symbol}")
def get_intraday(symbol: str, kind: str = "real", days: int = 1, date: str | None = None) -> dict:
    """单标的当日分时数据（默认 kind=real，测试页可传 kind=mock）。

    days=1 时按 date 参数（缺省「该市场当前交易日」）查 list_day；当日无数据时
    自动回退到最近一个有数据的日子 —— mock 回放的 tick 落在回放日目录
    (trade_date=replay_date, ≠今日), 不回退的话后端重启/前端刷新后分时图会消失。
    days>1 时返回最近 N 个「有数据」的交易日的合并 ticks（跨周末连续），用于
    美股全览连续轴 / 单时段取最近一段。

    注意缺省日期按市场交易日口径（美股美东 04:00 日界），不能用北京自然日：
    北京 17:00-24:00 期间美东交易日仍是前一日，按北京日期查会读到空分区。
    响应的 date = 实际返回数据的最新交易日；dates = 命中的交易日列表（升序）。
    """
    if kind not in ("real", "mock"):
        raise HTTPException(status_code=400, detail="kind must be real/mock")
    sym = symbol.strip().upper()
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    used_days: list[str] = []
    if days > 1:
        anchor = _parse_date_param(date)
        if anchor is None:
            anchor = (_mock_replay_day() if kind == "mock" else None) or current_trade_date(sym)
        if kind == "real":
            # 盘中新加入的标的: 先补开盘 → 加入时刻之前的历史分钟, 再查
            fr_backfill.ensure_intraday_history(sym, anchor)
        df, hit = scheduler.store().list_last_days(
            sym, n=min(int(days), 30), kind=kind, end=anchor
        )
        used_days = [d.isoformat() for d in hit]
        effective_date: str | None = used_days[-1] if used_days else None
    else:
        want = _parse_date_param(date)
        if want is None:
            # mock 回放历史日时要直接按回放日查: 按今日查会命中内存回退窗口,
            # 丢掉早盘(内存只保留最近 N 个分钟点)且把响应日期标成今日
            want = (_mock_replay_day() if kind == "mock" else None) or current_trade_date(sym)
        if kind == "real":
            fr_backfill.ensure_intraday_history(sym, want)
        df = scheduler.store().list_day(sym, want, kind=kind)
        if df.is_empty():
            latest = scheduler.store().latest_day_with_data(sym, kind=kind, before=want)
            if latest is not None and latest != want:
                want = latest
                df = scheduler.store().list_day(sym, want, kind=kind)
        effective_date = str(want)
        if not df.is_empty():
            used_days = [effective_date]
    df = _prefer_realtime_hk_source(sym, df, kind)
    resp = {
        "symbol": sym,
        "count": df.height,
        "rows": df.to_dicts() if not df.is_empty() else [],
    }
    if effective_date is not None:
        resp["date"] = effective_date
    resp["dates"] = used_days
    return resp


def _parse_date_param(raw: str | None) -> date | None:
    """'YYYY-MM-DD' → date; 非法/缺省返回 None。"""
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _session_day_of_df(df: Any) -> str:
    """行情所属交易日 (YYYY-MM-DD): 取 df 最新 ts_ms 按标的所属市场口径换算。

    mock 回放历史日期时 tick 时间戳落在回放日, 闸门跨日复位必须用它,
    不能按挂钟日期 (否则 18 号回放会被当成 21 号, 与真实交易日状态串台)。
    美股按美东 04:00 日界（北京日期会把美股盘中切成两天）。
    """
    try:
        if df is not None and not df.is_empty() and "ts_ms" in df.columns:
            ts = df["ts_ms"].max()
            if ts is not None and int(ts) > 0:
                sym = ""
                if "symbol" in df.columns and df.height > 0:
                    sym = str(df["symbol"][0] or "")
                return trade_date_of_ms(int(ts), sym).isoformat()
    except Exception:
        pass
    return datetime.now(CN_TZ).date().isoformat()


@router.get("/intraday-batch")
def get_intraday_batch(symbols: str, kind: str = "real") -> dict:
    """批量分时数据（自选股分时列 mock/real 视图切换用）。

    symbols: 逗号分隔的标的列表（与单标的接口同口径，最多 50 只）。
    返回 {data: {symbol: rows}}，rows 字段与 /intraday/{symbol} 一致。
    """
    if kind not in ("real", "mock"):
        raise HTTPException(status_code=400, detail="kind must be real/mock")
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:50]
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    mock_day = _mock_replay_day() if kind == "mock" else None
    if kind == "real" and syms:
        # 盘中新加入的标的: 批量补当日开盘以来的历史分钟 (内部有冷却/并发控制)
        fr_backfill.ensure_many(syms, None, kind=kind)
    data: dict[str, list[dict]] = {}
    for sym in syms:
        day = mock_day or current_trade_date(sym)
        df = scheduler.store().list_day(sym, day, kind=kind)
        if df.is_empty():
            latest = scheduler.store().latest_day_with_data(sym, kind=kind, before=day)
            if latest is not None:
                df = scheduler.store().list_day(sym, latest, kind=kind)
        df = _prefer_realtime_hk_source(sym, df, kind)
        data[sym] = df.to_dicts() if not df.is_empty() else []
    return {"kind": kind, "data": data}


# ── 超买超卖模块端点 ───────────────────────────────────────
# 超买超卖模块维护自己的独立标的清单（不依赖持仓T/自选股）；
# 标的 CRUD 在此路由组下，个股 enabled/disabled 控制是否参与评估
# 阈值/模块开关复用 PUT /api/free-realtime/config (overbought_pct / oversold_pct / modules)


@router.get("/overbought-oversold/symbols")
def get_overbought_oversold_symbols() -> dict:
    """返回超买超卖模块独立的标的清单（不与持仓T/自选股合并）。

    每项形如 {"symbol", "name", "enabled"}；前端用于列表渲染 + 增删开关。
    """
    items = fr_config.list_overbought_symbols()
    return {"items": items, "count": len(items)}


class OverboughtSymbolIn(BaseModel):
    symbol: str
    name: str | None = None


class OverboughtSymbolToggleIn(BaseModel):
    enabled: bool


class OverboughtSymbolThresholdsIn(BaseModel):
    # None 表示清除个股覆盖，回落到全局默认
    overbought_pct: float | None = None
    oversold_pct: float | None = None


def _ensure_oo_symbol(sym: str, items: list[dict]) -> None:
    """校验 symbol 在超买超卖清单中，不存在则 404（避免静默成功）。"""
    if not any(it.get("symbol") == sym for it in items):
        raise HTTPException(
            status_code=404, detail=f"symbol {sym} not in overbought list"
        )


@router.post("/overbought-oversold/symbols")
def post_overbought_oversold_symbol(payload: OverboughtSymbolIn) -> dict:
    """添加一个标的到超买超卖清单。

    已存在时仅更新 name，不重复加入；symbol 自动归一化（strip+upper）。
    """
    sym = (payload.symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol required")
    items = fr_config.add_overbought_symbol(sym, payload.name)
    return {"items": items, "count": len(items)}


@router.delete("/overbought-oversold/symbols/{symbol}")
def delete_overbought_oversold_symbol(symbol: str) -> dict:
    """从超买超卖清单中删除一个标的。"""
    sym = symbol.strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol required")
    items = fr_config.remove_overbought_symbol(sym)
    return {"items": items, "count": len(items)}


@router.put("/overbought-oversold/symbols/{symbol}")
def put_overbought_oversold_symbol(symbol: str, payload: OverboughtSymbolToggleIn) -> dict:
    """切换个股在超买超卖模块的 enabled 状态。"""
    sym = symbol.strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol required")
    items = fr_config.set_overbought_symbol_enabled(sym, bool(payload.enabled))
    _ensure_oo_symbol(sym, items)
    return {"symbol": sym, "enabled": bool(payload.enabled), "items": items}


@router.put("/overbought-oversold/symbols/{symbol}/thresholds")
def put_overbought_oversold_symbol_thresholds(
    symbol: str, payload: OverboughtSymbolThresholdsIn
) -> dict:
    """设置个股超买/超卖阈值；任一为 null 表示该方向回落到全局默认。"""
    sym = symbol.strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol required")
    try:
        items = fr_config.set_overbought_symbol_thresholds(
            sym, payload.overbought_pct, payload.oversold_pct
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _ensure_oo_symbol(sym, items)
    return {"symbol": sym, "items": items}


@router.get("/overbought-oversold/signals")
def get_overbought_oversold_signals(source: str = "real") -> dict:
    """在线评估当前已启用标的的超买超卖信号。

    source: "real"（默认，real tick 优先 mock 兜底）或 "mock"（mock tick 优先）。

    评估流程：
      1. 通过 fr_config.list_overbought_enabled_symbols() 拉取本模块 enabled 标的
      2. 从 RealtimeStore.list_today 取每个标的的最新 tick（real 优先，mock 兜底）
      3. 调用 overbought_oversold.evaluate，从 KlineRepository 取最近 4 日 raw_close
      4. 返回命中信号列表

    Returns:
        {"items": [Signal...], "count": N, "evaluated": N}
    """
    import polars as pl

    from app.data_providers.free_realtime.schemas import FREE_REALTIME_SCHEMA

    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    repo = _get_repo_from_app()
    if repo is None:
        return {"items": [], "count": 0, "evaluated": 0, "error": "repository not ready"}

    # 1. 拉取超买超卖模块自己的 enabled 标的
    symbols = fr_config.list_overbought_enabled_symbols()
    if not symbols:
        return {"items": [], "count": 0, "evaluated": 0}

    # 2. 取每个标的的最新 tick（source=mock 时 mock 优先，real 时 real 优先，互为兜底）
    latest_rows: list[dict] = []
    kinds = ("mock", "real") if source == "mock" else ("real", "mock")
    for sym in symbols:
        for kind in kinds:
            df = scheduler.store().list_today(sym, kind=kind)
            if not df.is_empty():
                latest_rows.append(df.tail(1).row(0, named=True))
                break
    if not latest_rows:
        return {"items": [], "count": 0, "evaluated": 0}

    tick_df = pl.DataFrame(latest_rows, schema=FREE_REALTIME_SCHEMA)

    # 3. 在线评估
    from app.services.free_realtime import overbought_oversold
    try:
        sigs = overbought_oversold.evaluate(tick_df, repo)
    except Exception as e:
        logger.warning("overbought-oversold evaluate failed: %s", e)
        return {"items": [], "count": 0, "evaluated": len(latest_rows), "error": str(e)}

    return {
        "items": [overbought_oversold.to_dict(s) for s in sigs],
        "count": len(sigs),
        "evaluated": len(latest_rows),
    }


# ── 超买超卖收盘报告端点 ───────────────────────────────────
class OoReportGenerateIn(BaseModel):
    categories: list[str] | None = None  # 缺省用已存偏好
    push: bool = True


class OoReportConfigIn(BaseModel):
    schedule_enabled: bool | None = None
    schedule_time: str | None = None  # "HH:MM"
    categories: list[str] | None = None
    ai_commentary: bool | None = None
    prompt: str | None = None  # 空串 = 恢复内置默认


@router.post("/overbought-oversold/report")
def post_oo_report(payload: OoReportGenerateIn) -> dict:
    """手动生成收盘报告（评估 → AI 总结 → 归档 → 推送）。"""
    from app.services.free_realtime import report as oo_report

    try:
        return oo_report.generate_report(payload.categories, push=payload.push)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.get("/overbought-oversold/reports")
def get_oo_reports() -> dict:
    """收盘报告归档列表（按日期倒序）。"""
    from app.services.free_realtime import report as oo_report

    return {"reports": oo_report.list_archives()}


@router.get("/overbought-oversold/reports/{trade_date}")
def get_oo_report_detail(trade_date: str) -> dict:
    """单份收盘报告归档详情。"""
    from app.services.free_realtime import report as oo_report

    data = oo_report.load_archive(trade_date)
    if data is None:
        raise HTTPException(status_code=404, detail="report not found")
    return data


@router.get("/overbought-oversold/report-config")
def get_oo_report_config() -> dict:
    """收盘报告配置（定时/类别/AI/提示词）。"""
    from app.services import ai_provider
    from app.services.free_realtime import config as fr_config

    return {
        "schedule_enabled": fr_config.get_oo_report_schedule_enabled(),
        "schedule_time": fr_config.get_oo_report_schedule_time(),
        "categories": fr_config.get_oo_report_categories(),
        "ai_commentary": fr_config.get_oo_report_ai_enabled(),
        "prompt": fr_config.get_oo_report_prompt(),
        "ai_configured": ai_provider.ai_configured(),
    }


@router.put("/overbought-oversold/report-config")
def put_oo_report_config(payload: OoReportConfigIn) -> dict:
    """更新收盘报告配置。"""
    from app.services.free_realtime import config as fr_config

    try:
        if payload.schedule_enabled is not None:
            fr_config.set_oo_report_schedule_enabled(payload.schedule_enabled)
        if payload.schedule_time is not None:
            fr_config.set_oo_report_schedule_time(payload.schedule_time)
        if payload.categories is not None:
            fr_config.set_oo_report_categories(payload.categories)
        if payload.ai_commentary is not None:
            fr_config.set_oo_report_ai_enabled(payload.ai_commentary)
        if payload.prompt is not None:
            fr_config.set_oo_report_prompt(payload.prompt)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return get_oo_report_config()


# ── 测试页端点 ─────────────────────────────────────────────
class MockConfigIn(BaseModel):
    symbols: list[str] | None = None
    base_prices: dict[str, float] | None = None
    names: dict[str, str] | None = None
    volatility_pct: float | None = None
    fail_rate: float | None = None
    seed: int | None = None
    acceleration: int | None = None
    start_time: str | None = None  # 虚拟时钟起点 "HH:MM"（默认 "09:15"）
    mode: str | None = None        # "random"=随机游走 | "real"=真实分时回放
    replay_date: str | None = None # 回放交易日 "YYYY-MM-DD"（real 模式生效; 空=最近交易日）


_test_state: dict[str, Any] = {
    "mock_running": False,
    "real_loop_running": False,
    "config": {
        "symbols": ["600000.SH"],
        "base_prices": {"600000.SH": 10.0},
        "names": {"600000.SH": "浦发银行"},
        "volatility_pct": 0.01,
        "fail_rate": 0.0,
        "seed": 42,
        "interval_seconds": 1.0,
        "acceleration": 1,
        "start_time": "09:15",
        "mode": "random",
        "replay_date": "",
    },
    "mock_thread": None,
    "real_thread": None,
    "lock": threading.Lock(),
    "last_tick_ms": 0.0,
    # mock 与 real 各自独立计 tick，方便前端按落盘模块分别展示
    "tick_count": 0,
    "mock_tick_count": 0,
    "real_tick_count": 0,
}
# 加速倍率白名单
_ACCELERATIONS = (1, 3, 10, 30, 60, 120, 300, 600, 1200)
# 流式 mock 最小睡眠间隔 (1200x/6s 间隔时约 200 tick/s)
_MIN_MOCK_SLEEP_SEC = 0.005
# 高速 mock 回放批量刷盘间隔（秒）：避免每个 tick 全量重写 parquet 拖慢高速回放
_MOCK_STORE_FLUSH_SEC = 0.5
# mock 虚拟时钟起点白名单（北京时间钟面）。
# "16:00"/"17:00" = 美股全时段回放起点（美东 04:00 盘前，夏令时/冬令时分别对应北京 16:00/17:00）；
# "09:00" = 美股夜盘起点（美东 20:00，冬令时对应北京 09:00）。
_ALLOWED_START_TIMES = (
    "09:15", "09:30", "10:30", "11:00", "13:00", "14:00",
    "21:30", "22:30", "08:00", "09:00", "16:00", "17:00",
)


def _latest_ts_ms(df: Any) -> float:
    """从 df 中取最新 tick 的 ts_ms。

    - 优先用 df 自带的 ts_ms（mock 虚拟时钟 / real provider 已 stamp 过的轮询时间）
    - 若 df 为空或 ts_ms 列异常，回退到 time.time() * 1000
    """
    try:
        if df.is_empty():
            return time.time() * 1000
        series = df["ts_ms"]
        if series.len() == 0:
            return time.time() * 1000
        # 取最后一行（最新 tick）；polars Series 末项即最新
        last_val = series.to_list()[-1]
        if last_val is None or int(last_val) <= 0:
            return time.time() * 1000
        return float(last_val)
    except Exception:
        return time.time() * 1000



@test_router.get("/mock/config")
def get_mock_config() -> dict:
    with _test_state["lock"]:
        cfg = dict(_test_state["config"])
    return {
        "config": cfg,
        "running": _test_state["mock_running"],
        "accelerations": list(_ACCELERATIONS),
    }


@test_router.get("/mock/replay-days")
def get_replay_days(symbol: str) -> dict:
    """真实分时回放: 返回该标的最近可回放的交易日列表（降序）。

    数据源为腾讯分钟 K 线，结果优先复用内存/磁盘日期缓存与本地已抓取的
    replay_cache 分钟线日期，仅在缓存缺失时访问外部源。
    拉取失败返回 error 字段，前端展示提示。
    """
    from app.data_providers.free_realtime.replay import list_replay_dates

    try:
        dates = list_replay_dates(symbol.strip())
        if not dates:
            return {"dates": [], "error": "未获取到分钟K线数据（检查标的代码或网络）"}
        return {"dates": dates, "error": None}
    except Exception as e:  # pragma: no cover - 防御
        return {"dates": [], "error": str(e)}


def _resolve_symbol_names(symbols: list[str]) -> dict[str, str]:
    """解析标的展示中文名: instruments 维表优先, 持仓T自带 name 兜底。"""
    if not symbols:
        return {}
    names: dict[str, str] = {}
    try:
        repo = _get_repo_from_app()
        if repo is not None:
            names.update({s: n for s, n in repo.get_name_map(symbols).items() if n})
    except Exception:
        pass
    try:
        from app.custom.easyquotation_t_signal import POLLER
        for it in POLLER.positions().list_all():
            sym = str(it.get("symbol") or "")
            nm = str(it.get("name") or "").strip()
            if sym and nm and nm != sym:
                names.setdefault(sym, nm)
    except Exception:
        pass
    return names


@test_router.get("/collect-symbols")
def get_collect_symbols() -> dict:
    """返回三个模块当前已启用的标的列表（mock 与真实循环共用）。

    附带中文名与来源模块，供测试页/配置页「标的来源（共享）」展示：
    source ∈ position_t / watchlist / overbought_oversold（同一标的可属多模块，取首个命中）。
    """
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    symbols = scheduler.collect_symbols()

    # 来源模块归属（运行时判断，与各模块 collector 同口径）
    def _in_position_t(sym: str) -> bool:
        try:
            from app.custom.easyquotation_t_signal import POLLER
            from app.services.free_realtime import config as fr_config
            # 与 collector 同口径：仅看模块开关（mock 循环绕过全局开关）
            return (fr_config.get_module_enabled("position_t")
                    and sym in POLLER.positions().list_enabled_symbols())
        except Exception:
            return False

    def _in_watchlist(sym: str) -> bool:
        try:
            from app.services import watchlist
            from app.services.free_realtime import config as fr_config
            return fr_config.get_module_enabled("watchlist") and any(
                r.get("symbol") == sym for r in watchlist.list_symbols()
            )
        except Exception:
            return False

    def _in_overbought(sym: str) -> bool:
        try:
            from app.services.free_realtime import config as fr_config
            return fr_config.get_module_enabled("overbought_oversold") and (
                sym in fr_config.list_overbought_enabled_symbols()
            )
        except Exception:
            return False

    name_map = _resolve_symbol_names(symbols)

    items = []
    for sym in symbols:
        if _in_position_t(sym):
            source = "position_t"
        elif _in_overbought(sym):
            source = "overbought_oversold"
        elif _in_watchlist(sym):
            source = "watchlist"
        else:
            source = ""
        items.append({"symbol": sym, "name": name_map.get(sym, ""), "source": source})

    return {
        "symbols": symbols,
        "items": items,
        "running_mock": _test_state["mock_running"],
        "running_real": _test_state["real_loop_running"],
    }


@test_router.put("/mock/config")
def put_mock_config(payload: MockConfigIn) -> dict:
    with _test_state["lock"]:
        cfg = dict(_test_state["config"])
        if payload.symbols is not None:
            cfg["symbols"] = list(payload.symbols)
        if payload.base_prices is not None:
            cfg["base_prices"] = dict(payload.base_prices)
        if payload.names is not None:
            cfg["names"] = dict(payload.names)
        if payload.volatility_pct is not None:
            cfg["volatility_pct"] = max(0.0, min(0.2, float(payload.volatility_pct)))
        if payload.fail_rate is not None:
            cfg["fail_rate"] = max(0.0, min(1.0, float(payload.fail_rate)))
        if payload.seed is not None:
            cfg["seed"] = int(payload.seed)
        if payload.acceleration is not None:
            if int(payload.acceleration) not in _ACCELERATIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"acceleration must be in {list(_ACCELERATIONS)}",
                )
            cfg["acceleration"] = int(payload.acceleration)
        if payload.start_time is not None:
            raw = str(payload.start_time).strip()
            if raw not in _ALLOWED_START_TIMES:
                raise HTTPException(
                    status_code=400,
                    detail=f"start_time must be in {list(_ALLOWED_START_TIMES)}",
                )
            if _test_state["mock_running"] and raw != cfg.get("start_time"):
                raise HTTPException(
                    status_code=400,
                    detail="mock 运行中不允许修改 start_time（会打断时间轴），请先停止",
                )
            cfg["start_time"] = raw
        if payload.mode is not None:
            mode = str(payload.mode).strip()
            if mode not in ("random", "real"):
                raise HTTPException(
                    status_code=400, detail="mode must be random/real"
                )
            if _test_state["mock_running"] and mode != cfg.get("mode"):
                raise HTTPException(
                    status_code=400,
                    detail="mock 运行中不允许切换数据模式，请先停止",
                )
            cfg["mode"] = mode
        if payload.replay_date is not None:
            raw_date = str(payload.replay_date).strip()
            if raw_date:
                try:
                    datetime.strptime(raw_date, "%Y-%m-%d")
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="replay_date must be YYYY-MM-DD",
                    ) from None
            if _test_state["mock_running"] and raw_date != cfg.get("replay_date", ""):
                raise HTTPException(
                    status_code=400,
                    detail="mock 运行中不允许切换回放日期，请先停止",
                )
            cfg["replay_date"] = raw_date
        _test_state["config"] = cfg
        # 重置 MockProvider 实例状态
        from app.data_providers.free_realtime.registry import get_provider

        provider = get_provider("mock")
        provider.set_config(cfg)
    return {"config": cfg, "running": _test_state["mock_running"]}


@test_router.post("/mock/start")
def start_mock_loop() -> dict:
    """启动 mock 循环查询：固定线程按 mock interval 倒推真实间隔拉取。"""
    with _test_state["lock"]:
        if _test_state["mock_running"]:
            return {"ok": True, "already_running": True}
        from app.data_providers.free_realtime.registry import get_provider

        provider = get_provider("mock")
        provider.set_config(_test_state["config"])
        _test_state["mock_running"] = True
        _test_state["tick_count"] = 0
        _test_state["mock_tick_count"] = 0
        t = threading.Thread(target=_mock_loop, daemon=True, name="free-realtime-mock")
        _test_state["mock_thread"] = t
    t.start()
    return {"ok": True}


@test_router.post("/mock/stop")
def stop_mock_loop() -> dict:
    with _test_state["lock"]:
        _test_state["mock_running"] = False
        thread = _test_state["mock_thread"]
    if thread:
        thread.join(timeout=5)
    with _test_state["lock"]:
        _test_state["mock_thread"] = None
    return {"ok": True}


@test_router.post("/real/start")
def start_real_loop() -> dict:
    """启动真实循环查询（绕过交易时段与全局开关，仅测试页用）。"""
    with _test_state["lock"]:
        if _test_state["real_loop_running"]:
            return {"ok": True, "already_running": True}
        _test_state["real_loop_running"] = True
        _test_state["tick_count"] = 0
        _test_state["real_tick_count"] = 0
        t = threading.Thread(target=_real_loop, daemon=True, name="free-realtime-test")
        _test_state["real_thread"] = t
    t.start()
    return {"ok": True}


@test_router.post("/real/stop")
def stop_real_loop() -> dict:
    with _test_state["lock"]:
        _test_state["real_loop_running"] = False
        thread = _test_state["real_thread"]
    if thread:
        thread.join(timeout=5)
    with _test_state["lock"]:
        _test_state["real_thread"] = None
    return {"ok": True}


@test_router.get("/status")
def test_status() -> dict:
    with _test_state["lock"]:
        return {
            "mock_running": _test_state["mock_running"],
            "real_loop_running": _test_state["real_loop_running"],
            "last_tick_ms": _test_state["last_tick_ms"],
            "tick_count": _test_state["tick_count"],
            "mock_tick_count": _test_state["mock_tick_count"],
            "real_tick_count": _test_state["real_tick_count"],
        }


def _clear_mock_replay_runtime() -> tuple[int, dict[str, int]]:
    """清空 mock 回放产生运行时引用与信号状态, 保留 replay_cache 原始分钟线。"""
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    removed = scheduler.store().clear_kind("mock")
    with _test_state["lock"]:
        _test_state["mock_tick_count"] = 0
        _test_state["last_tick_ms"] = 0.0
    # 联动清理持仓T的 mock 测试数据 (懒加载避免模块级循环导入; 失败不阻塞主清空)
    t_signal_cleaned: dict[str, int] = {}
    try:
        from app.custom.easyquotation_t_signal import POLLER as T_SIGNAL_POLLER

        t_signal_cleaned = T_SIGNAL_POLLER.clear_mock_test_data()
    except Exception as e:  # pragma: no cover - 防御: 清理联动不应拖垮测试页
        logger.warning("clear mock: 持仓T测试数据清理失败: %s", e)
    # 释放 MockProvider 内存中的回放日引用，下次启动从磁盘 replay_cache 重新加载
    try:
        from app.data_providers.free_realtime.registry import get_provider

        provider = get_provider("mock")
        clear_fn = getattr(provider, "clear_replay_memory", None)
        if callable(clear_fn):
            clear_fn()
    except Exception as e:  # pragma: no cover - 防御
        logger.debug("clear mock: MockProvider 回放内存清理失败: %s", e)
    # 超买超卖推送闸门复位，否则同日重跑时残留 active 会吞掉首报
    try:
        _oo_push_gate.reset()
    except Exception as e:  # pragma: no cover - 防御
        logger.warning("clear mock: 超买超卖闸门复位失败: %s", e)
    return removed, t_signal_cleaned


@test_router.post("/mock/reset")
def reset_mock_replay() -> dict:
    """重置回放状态: 清空 mock 分时引用、持仓T/超买超卖信号与闸门，保留分钟线缓存。"""
    with _test_state["lock"]:
        if _test_state["mock_running"]:
            raise HTTPException(status_code=400, detail="mock 运行中，请先停止")
    removed, t_signal_cleaned = _clear_mock_replay_runtime()
    return {
        "ok": True,
        "removed": removed,
        "t_signal": t_signal_cleaned,
        "overbought_gate_reset": True,
        "replay_cache_preserved": True,
    }


@test_router.post("/clear")
def clear_storage(kind: str = "real") -> dict:
    """一键清空指定 kind 的所有落盘 + 内存窗口 + 测试状态计数。

    kind=mock 时联动清理持仓T/超买超卖信号状态与 MockProvider 内存回放引用，
    但不删除 user_data/replay_cache 中已抓取的真实分钟线，下次启动可直接复用。
    """
    if kind not in ("real", "mock"):
        raise HTTPException(status_code=400, detail="kind must be real/mock")
    if kind == "mock":
        removed, t_signal_cleaned = _clear_mock_replay_runtime()
    else:
        scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
        removed = scheduler.store().clear_kind("real")
        # 同步清空测试页状态：real tick_count 归零 + last_tick_ms 归零
        with _test_state["lock"]:
            _test_state["real_tick_count"] = 0
            _test_state["last_tick_ms"] = 0.0
        t_signal_cleaned = {}
    return {"ok": True, "removed": removed, "kind": kind, "t_signal": t_signal_cleaned}


# ── 后台循环（mock） ──────────────────────────────────────
def _mock_loop() -> None:
    """Mock 循环：按 acceleration 节奏生成 tick。

    两阶段（"两个接口"）:
      1. 启动时一次性 backfill 9:15 → start_time 段（如果 start_time > 09:15），
         一批推送进 store——让分时图打开就有 9:15-10:00 的完整曲线
      2. 之后按 interval_sec / acceleration 节奏生成 1 个 tick/循环，逐步推进
         ——让分时图随时间向右延伸

    时间轴约定（与 MockProvider.backfill 一致）:
      - backfill 末尾 mock_clock 停在 start_time - interval_sec
      - 流式第一次 get_realtime 推进到 start_time，tick 在 start_time
      - 无重叠、无间隙
    """
    from datetime import datetime, timedelta
    from datetime import time as dt_time

    from app.data_providers.free_realtime.registry import get_provider
    from app.markets import CN_TZ

    provider = get_provider("mock")
    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    store = scheduler.store()
    resolved_names: dict[str, str] = {}

    def _sync_names(syms: list[str]) -> None:
        """补齐 mock 行情的标的展示名 (与测试页标的来源同一名称解析口径)。"""
        missing = [str(s) for s in syms if str(s) and not resolved_names.get(str(s))]
        if not missing:
            return
        found = _resolve_symbol_names(missing)
        if found:
            resolved_names.update(found)
            provider.set_names(found)

    # ── 计算回放范围与起点 ─
    # start_time 仅作为 mock 时钟起点（北京钟面时间）；回填起点按各市场本地开盘时间
    # 计算（A/HK 09:15，美股美东 09:30 自动换算夏令时/冬令时）。
    interval_sec = max(1, int(fr_config.get_interval_sec()))
    # 先初始化兜底值：except 分支会引用，避免 NameError 杀死 mock 线程
    now_real = datetime.now(CN_TZ)
    today_0915 = datetime(
        now_real.year, now_real.month, now_real.day, 9, 15, tzinfo=CN_TZ
    )
    mock_start = today_0915
    try:
        with _test_state["lock"]:
            cfg = dict(_test_state["config"])
        start_raw = cfg.get("start_time")
        if start_raw:
            h, m = str(start_raw).strip().split(":")
            t_start = dt_time(int(h), int(m))
            mock_start = datetime(
                now_real.year, now_real.month, now_real.day,
                t_start.hour, t_start.minute, tzinfo=CN_TZ,
            )
            if cfg.get("mode") == "real" and cfg.get("replay_date"):
                rd = datetime.strptime(str(cfg["replay_date"]), "%Y-%m-%d").date()
                mock_start = mock_start.replace(year=rd.year, month=rd.month, day=rd.day)
    except Exception as e:
        logger.warning("mock clock init failed: %s", e)
        mock_start = today_0915

    base_start = today_0915
    try:
        initial_syms = scheduler.collect_symbols()
        if initial_syms:
            if (
                _test_state["config"].get("mode") == "real"
                and _test_state["config"].get("replay_date")
            ):
                # 美股全时段回放：起点对齐回放交易日的时段锚点（盘前/开盘/夜盘）
                mock_start = provider.align_replay_start(mock_start, initial_syms)
            base_start = provider.mock_session_start(initial_syms, mock_start)
    except Exception as e:
        logger.warning("mock session base init failed: %s", e)
    today_0915 = base_start

    # ── 接口 1：backfill 9:15 → start_time（一气呵成） ─
    # 仅当 start_time > 09:15 时回放，避免起点本身在 09:15 的无意义回放。
    # backfill 后 mock_clock 停在 mock_start - interval_sec，留给流式接管。
    symbols_bf: list[str] = []  # 启动 backfill 覆盖的标的（显式变量，不用 NameError 判分支）
    try:
        if mock_start > today_0915:
            symbols_bf = scheduler.collect_symbols()
            if symbols_bf:
                _sync_names(symbols_bf)
                bf_df = provider.backfill(
                    symbols_bf, today_0915, mock_start, float(interval_sec)
                )
                if not bf_df.is_empty():
                    scheduler.store().append(bf_df, kind="mock")
                    with _test_state["lock"]:
                        # tick_count 口径 = 标的×tick 行数（与流式循环一致）
                        _test_state["tick_count"] += bf_df.height
                        _test_state["mock_tick_count"] += bf_df.height
                        _test_state["last_tick_ms"] = _latest_ts_ms(bf_df)
                    logger.info(
                        "mock backfill: %d ticks from %s to %s",
                        bf_df.height,
                        today_0915.strftime("%H:%M:%S"),
                        mock_start.strftime("%H:%M:%S"),
                    )
        else:
            # start_time <= 09:15：不需要 backfill，把 clock 设到 mock_start - interval
            # 让流式第一次 tick 落在 mock_start（与 backfill 后的衔接约定一致）
            provider.set_mock_clock(
                mock_start - timedelta(seconds=interval_sec), keep_date=True
            )
    except Exception as e:
        logger.warning("mock backfill failed: %s", e)
        provider.set_mock_clock(
            mock_start - timedelta(seconds=interval_sec), keep_date=True
        )

    # ── 接口 2：1-tick-per-interval 流式生成 ─
    # 已 backfill 过的标的集合：mock 运行中新加入的标的（三个模块开关/清单变化）
    # 需要增量补抓 9:15 → 当前虚拟时钟 段，否则新标的分时图前段为空。
    backfilled: set[str] = set(symbols_bf)

    def _backfill_new_symbols(new_syms: list[str], until_dt) -> None:
        """对 mock 运行中新加入的标的增量回填 9:15 → until_dt 段。

        backfill 会重置共享虚拟时钟，这里先保存后恢复，保证主循环时间轴无缝。
        """
        saved_clock = provider.mock_clock()
        try:
            bf_df = provider.backfill(
                new_syms, today_0915, until_dt, float(interval_sec)
            )
            if not bf_df.is_empty():
                scheduler.store().append(bf_df, kind="mock")
                try:
                    import polars as pl
                    scheduler.dispatch_mock(
                        bf_df.filter(
                            pl.col("ts_ms") == bf_df["ts_ms"].max()
                        )
                    )
                except Exception as e:
                    # 不吞掉：新标的的首批信号评估失败应有迹可循
                    logger.debug(
                        "mock incremental backfill dispatch failed: %s", e
                    )
                logger.info(
                    "mock incremental backfill: %d symbols × %d ticks to %s",
                    len(new_syms),
                    bf_df.height // max(1, len(new_syms)),
                    until_dt.strftime("%H:%M:%S"),
                )
        except Exception as e:
            logger.warning("mock incremental backfill failed: %s", e)
        finally:
            if saved_clock is not None:
                provider.set_mock_clock(saved_clock, keep_date=True)

    last_store_flush = time.monotonic()
    while True:
        with _test_state["lock"]:
            if not _test_state["mock_running"]:
                break
            cfg = dict(_test_state["config"])
        # tick 间隔跟随用户在「A股免费实时行情」配置面板设置的刷新间隔
        # （interval_sec，范围 6..60 秒），与真实循环查询同口径。
        # acceleration 仍是测试页加速倍率：真实睡眠 = interval_sec / acceleration。
        # 虚拟时钟推进步长 = interval_sec（每个 tick 代表 interval_sec 秒虚拟时间）。
        interval_sec = max(1, int(fr_config.get_interval_sec()))
        provider.set_tick_interval(float(interval_sec))
        # Mock 标的来自三个模块 collector（持仓T / 自选股 / 超买超卖）
        # 这样测试页与真实循环共享同一份标的列表，避免重复配置
        symbols = scheduler.collect_symbols()
        _sync_names(symbols)
        # 增量回填：mock 运行中新加入的标的补抓 9:15 → 当前虚拟时钟 段
        new_syms = [s for s in symbols if s not in backfilled]
        if new_syms:
            backfilled.update(new_syms)
            try:
                current_clock = provider.mock_clock()
                if current_clock is not None and current_clock > today_0915:
                    _backfill_new_symbols(new_syms, current_clock)
            except Exception as e:
                logger.warning("mock new-symbol backfill check failed: %s", e)
        if symbols:
            df = provider.get_realtime(symbols)
            if not df.is_empty():
                store.append(df, kind="mock", defer=True)
                # mock 全链路：把虚拟 tick 广播给模块回调（超买超卖/持仓T 评估 + 推送）
                try:
                    scheduler.dispatch_mock(df)
                except Exception as e:
                    logger.warning("mock dispatch to modules failed: %s", e)
                # 用最新 tick 的 ts_ms（虚拟时钟推进后的时间戳）作为「最近 tick」，
                # 而不是 time.time()（真实挂钟时间戳）。这样前端显示就能反映 mock
                # 虚拟时钟推进到的时间（如 9:15、9:16…），与起点 start_time 一致。
                last_ms = _latest_ts_ms(df)
                with _test_state["lock"]:
                    _test_state["last_tick_ms"] = last_ms
                    # 口径 = 标的×tick 行数（与 backfill 分支一致）
                    _test_state["tick_count"] += df.height
                    _test_state["mock_tick_count"] += df.height
                # 每 0.5s 真实时间合并写一次盘（高速回放批量刷盘）
                if time.monotonic() - last_store_flush >= _MOCK_STORE_FLUSH_SEC:
                    store.flush("mock")
                    last_store_flush = time.monotonic()
        # 真实睡眠间隔 = interval_sec / acceleration
        # interval_sec 与真实循环查询同口径（用户在「A股免费实时行情」配置面板设置）
        accel = max(1, int(cfg.get("acceleration", 1)))
        sleep_sec = max(_MIN_MOCK_SLEEP_SEC, interval_sec / accel)
        slept = 0.0
        step = min(0.05, sleep_sec)
        while slept < sleep_sec:
            with _test_state["lock"]:
                if not _test_state["mock_running"]:
                    break
            time.sleep(step)
            slept += step

    try:
        store.flush("mock")
    except Exception as e:  # pragma: no cover - 防御: 停止时兜底落盘不应阻止线程退出
        logger.warning("mock final flush failed: %s", e)


def _real_loop() -> None:
    """真实循环：按调度器配置 interval 轮询勾选源。"""
    from app.data_providers.free_realtime.registry import get_provider

    scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()
    while True:
        with _test_state["lock"]:
            if not _test_state["real_loop_running"]:
                break
        sources = fr_config.get_sources()
        if not sources:
            time.sleep(1.0)
            continue
        symbols_all = scheduler.collect_symbols()
        eligible = []
        for name in sources:
            try:
                p = get_provider(name)
            except ValueError:
                continue
            if any(p.supports_symbol(s) for s in symbols_all):
                eligible.append(name)
        if not eligible:
            time.sleep(1.0)
            continue
        idx = _test_state.setdefault("real_idx", 0) % len(eligible)
        with _test_state["lock"]:
            _test_state["real_idx"] = idx + 1
        source = eligible[idx]
        try:
            provider = get_provider(source)
            symbols = [s for s in symbols_all if provider.supports_symbol(s)]
            if symbols:
                df = provider.get_realtime(symbols)
                if not df.is_empty():
                    scheduler.store().append(df, kind="real")
                    # 与 mock loop 一致：用最新 tick 自带的 ts_ms 作为「最近 tick」，
                    # 而不是 time.time()。base provider 已用 _stamp_poll_time 覆盖
                    # ts_ms 为本地轮询时间，与原行为等价但更精确。
                    last_ms = _latest_ts_ms(df)
                    with _test_state["lock"]:
                        _test_state["last_tick_ms"] = last_ms
                        # 口径 = 标的×tick 行数（与 mock 循环一致）
                        _test_state["tick_count"] += df.height
                        _test_state["real_tick_count"] += df.height
        except Exception as e:
            logger.warning("test real loop tick failed: %s", e)
        interval = fr_config.get_interval_sec()
        slept = 0.0
        while slept < interval:
            with _test_state["lock"]:
                if not _test_state["real_loop_running"]:
                    break
            time.sleep(0.2)
            slept += 0.2


# ── 扩展注册 ───────────────────────────────────────────────
def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.include_router(router)
    registrar.include_router(test_router)


def startup(context: ExtensionContext) -> None:
    """启动钩子：注册各模块 collector + 调度器自动启动。"""
    del context  # 未使用
    try:
        scheduler = fr_scheduler.FreeRealtimeScheduler.get_instance()

        # 注册自选股 collector（如果该模块开启）
        try:
            from app.services import watchlist
            from app.services.free_realtime import config as fr_config

            if fr_config.get_module_enabled("watchlist"):

                def _watchlist_collector() -> list[str]:
                    rows = watchlist.list_symbols()
                    return [str(r.get("symbol") or "") for r in rows if r.get("symbol")]

                scheduler.register_collector(_watchlist_collector)
                logger.info("watchlist collector attached to free_realtime")
        except Exception as e:
            logger.warning("watchlist collector attach failed: %s", e)

        # 注册超买超卖回调
        try:
            from app.services.free_realtime import config as fr_config
            from app.services.free_realtime import overbought_oversold

            if fr_config.get_module_enabled("overbought_oversold"):
                # repository 由 main 注入到 app.state，启动时已就绪；这里延后取
                def _overbought_callback(df, source: str = "real") -> None:
                    # 只评估本模块 enabled 候选（见 filter_oo_candidate_quotes 说明）
                    enabled = set(fr_config.list_overbought_enabled_symbols())
                    eval_df = filter_oo_candidate_quotes(df, enabled)
                    if source == "real":
                        # 按标的所属市场做休市过滤：A 股收盘后不能因为港股仍在
                        # 交易就用 A 股最后快照触发超买超卖。
                        eval_df = filter_open_market_quotes(eval_df)
                        # 集合竞价静默也按标的市场判断：A 股 14:57-15:00 竞价时
                        # 港股仍连续交易，不能被全局 A 股竞价窗口一起静默。
                        if eval_df is not None and not eval_df.is_empty():
                            keep = [
                                str(s) for s in eval_df["symbol"].to_list()
                                if s and not fr_scheduler.is_symbol_auction_now(str(s))
                            ]
                            if len(keep) != eval_df.height:
                                eval_df = eval_df.filter(eval_df["symbol"].is_in(keep))
                    if eval_df is None or eval_df.is_empty():
                        return
                    try:
                        repo = _get_repo_from_app()
                    except Exception:
                        return
                    sigs = overbought_oversold.evaluate(eval_df, repo)
                    # 本轮成功报价标的集合：只统计候选池，用于推送层识别条件解除。
                    # 用全市场 df 会把 15 只票都登记为「已报价」，污染闸门解除口径。
                    try:
                        quoted = {
                            str(s).strip().upper() for s in eval_df["symbol"].to_list() if s
                        }
                    except Exception:
                        quoted = set()
                    day = _session_day_of_df(eval_df)
                    _push_overbought_signals(
                        sigs, source=source, quoted_symbols=quoted, day=day
                    )

                fr_scheduler.FreeRealtimeScheduler.register_module_callback(_overbought_callback)

                # 超买超卖 collector：只返回本模块 enabled 标的清单。
                # 调度器内部 collector 会自动把 持仓T + 自选股 + 超买超卖 三者去重合并。
                def _overbought_collector() -> list[str]:
                    return fr_config.list_overbought_enabled_symbols()

                scheduler.register_collector(_overbought_collector)
                logger.info("overbought_oversold attached to free_realtime")
        except Exception as e:
            logger.warning("overbought_oversold attach failed: %s", e)

        fr_scheduler.auto_start_if_enabled()

        # 收盘报告定时守护线程（内部判断开关，未开启时空转）
        from app.services.free_realtime import report as oo_report
        oo_report.auto_start_report_scheduler()
    except Exception as e:
        logger.warning("free_realtime scheduler auto-start failed: %s", e)


def filter_oo_candidate_quotes(df, enabled: set[str]):
    """把调度器的全市场行情 df 收敛到超买超卖模块 enabled 候选池。

    调度器把 持仓T + 自选股 + 超买超卖 三池合并成一个全市场 df 传给每个
    module callback。不过滤则持仓T/自选股的票会用全局默认阈值一起评估推送
    （用户实测：只启用 2 个候选却推了 15 只票）。页面接口 get_signals 同样
    只取 enabled 候选，两边口径必须一致。
    """
    if not enabled:
        return df.clear()
    try:
        return df.filter(df["symbol"].is_in(list(enabled)))
    except Exception:
        # df 结构异常时保守返回空，避免污染推送闸门
        return df.clear()


def filter_open_market_quotes(df):
    """只保留所属市场当前开市的报价（real 链路用）。

    调度器只要任一市场在交易就会抓整批混合标的（例如 A 股 15:00 收盘后
    港股仍在交易），不能把已收盘 A 股的最后快照当成实时行情重新评估。
    mock 链路走虚拟时钟，由调用方跳过本过滤。
    """
    if df is None or df.is_empty():
        return df
    try:
        symbols = [str(s) for s in df["symbol"].to_list() if s]
        keep = [s for s in symbols if is_symbol_trading_now(s)]
        if len(keep) == df.height:
            return df
        return df.filter(df["symbol"].is_in(keep))
    except Exception:
        return df.clear()


def _get_repo_from_app():
    """从 FastAPI app.state 取 KlineRepository（仅在请求上下文外调用）。

    优先从 main 模块全局 app.state 取（启动后已就绪）；
    若该路径失败（如测试环境未初始化 app.state），返回 None 由调用方兜底。
    """
    try:
        from app.main import app

        repo = getattr(app.state, "repo", None)
        if repo is not None:
            return repo
    except Exception as e:
        logger.debug("get repo from app.state failed: %s", e)
    return None


# 推送闸门（边沿触发）：条件持续期间不重复推，仅「进入条件」与「恶化跨档」放行，
# 替代旧的固定 60s 时间冷却（旧逻辑在长期超卖/超买时每分钟轰炸一次）
from app.services.free_realtime.signal_gate import SignalGate  # noqa: E402

_oo_push_gate = SignalGate()


def _push_overbought_signals(
    sigs,
    source: str = "real",
    quoted_symbols: set[str] | None = None,
    day: str | None = None,
) -> None:
    """超买超卖信号推送 — 复用 review_push_channels。mock 链路带 [MOCK] 前缀。

    消息抑制：边沿触发（SignalGate）——
      进入条件推 1 次；持续期间静默；偏离恶化跨档（偏离量再深一个阈值档）重报
      「继续恶化」；解除不推送。

    quoted_symbols: 本轮成功报价的标的集合。用于区分「有报价但条件解除」（须
      解除 active、下次进入重新 fire）与「漏数据/停牌」（条件未知，保留 active，
      避免数据恢复后重复推送）。None 时退化为旧口径（仅按命中集合解除）。
    day: 交易日标识（YYYY-MM-DD）；跨日自动清空闸门，避免昨日残留吞掉今日首报。
    """
    from app.services.free_realtime import overbought_oversold

    now_s = time.time()
    # 推送前快照闸门状态：若所有渠道推送失败，回滚本轮放行，
    # 使下轮可重推（否则信号被"已推送"状态吞掉，永久丢失）。
    snap = _oo_push_gate.snapshot()
    seen: set[str] = set()
    pending: list[tuple[str, dict]] = []
    escalated: set[str] = set()
    for s in sigs:
        d = overbought_oversold.to_dict(s)
        key = f"{d['symbol']}:{d['direction']}"
        seen.add(key)
        thr = d.get("threshold_pct") or 0.0
        level = int(abs(d["deviation_pct"]) / thr) if thr > 0 else 0
        act = _oo_push_gate.feed(key, True, level=level, now=now_s, day=day)
        if act:
            pending.append((key, d))
            if act == "escalate":
                escalated.add(key)

    # 解除口径：本轮「成功报价」的标的中，未命中信号的视为条件已解除；
    # 没报价的标的（漏数据/停牌）不解除，避免恢复后重复推送。
    if quoted_symbols is not None:
        for sym in quoted_symbols:
            for direction in ("overbought", "oversold"):
                k = f"{sym}:{direction}"
                if k not in seen:
                    _oo_push_gate.feed(k, False, now=now_s, day=day)
    else:
        # 兼容旧调用：没有报价集合时用命中集合做 sweep
        _oo_push_gate.sweep(seen)

    delivered = False
    # try 只包推送调用本身：信号组装/名称解析的 bug 不应被静默吞掉
    try:
        from app.services import preferences, webhook_adapter

        channels = preferences.get_review_push_channels()
        if not channels or not pending:
            return
        mock_tag = "[MOCK] " if source == "mock" else ""
        # 中文名兜底：mock 链路 name 可能回落为代码本身；
        # 这里从超买超卖标的清单（含 name 字段）反查中文名，避免 "300757.SZ(300757.SZ)"
        try:
            name_map = {
                it.get("symbol"): it.get("name")
                for it in fr_config.list_overbought_symbols()
                if it.get("symbol") and it.get("name")
            }
        except Exception as e:
            logger.debug("overbought name_map build failed: %s", e)
            name_map = {}
        # 兜底二: 持仓 T 标的清单的名称 (mock 链路报价 name 常回落为代码本身,
        # 且标的可能不在超买超卖清单里); setdefault 保持清单名称优先
        try:
            from app.custom.easyquotation_t_signal import PositionTStore

            for it in PositionTStore().list_all():
                sym, nm = it.get("symbol"), it.get("name")
                if sym and nm and nm != sym:
                    name_map.setdefault(sym, nm)
        except Exception as e:
            logger.debug("overbought position-name fallback failed: %s", e)
        lines = []
        for key, d in pending:
            arrow = "↑超买" if d["direction"] == "overbought" else "↓超卖"
            name = d["name"]
            if not name or name == d["symbol"]:
                name = name_map.get(d["symbol"], "")
            # 中文名在前；确实查不到中文名时只展示一次代码，不重复
            head = (
                f"{name}({d['symbol']})" if name and name != d["symbol"]
                else d["symbol"]
            )
            suffix = " （偏离继续恶化）" if key in escalated else ""
            # 行情时间：让接收方识别信号基于哪一刻的报价，避免陈旧报价被当作实时
            try:
                quote_time = datetime.fromtimestamp(
                    d["ts_ms"] / 1000, CN_TZ
                ).strftime("%H:%M:%S") if d.get("ts_ms") else "--:--:--"
            except (ValueError, OSError, OverflowError):
                quote_time = "--:--:--"
            # 判定依据：MA5=(前4日收盘+当日实时价)/5；偏离=(现价-MA5)/MA5。
            # 完整计算详情默认不播报（正文只留结论数字），由「工具测试」页
            # 的「播报加 MA 计算详情」开关控制，避免群里消息过长。
            detail_suffix = ""
            if fr_config.get_push_ma_detail():
                formula = d.get("ma5_formula") or f"MA5 {d['ma5']:.2f}"
                detail_suffix = (
                    f"\n    依据: {formula}；"
                    f"偏离=({d['last_price']:.2f}-{d['ma5']:.2f})/{d['ma5']:.2f}"
                    f"={d['deviation_pct']:+.2f}%"
                    f"{'，绝对值已达阈值' if abs(d['deviation_pct']) >= d['threshold_pct'] else ''}"
                )
            lines.append(
                f"- {head} 现 {d['last_price']:.2f} "
                f"MA5 {d['ma5']:.2f} 偏离 {d['deviation_pct']:+.2f}% "
                f"阈值 {d['threshold_pct']:.2f}% {arrow} "
                f"行情 {quote_time}{suffix}{detail_suffix}"
            )
        body = "\n".join(lines)
        title = f"{mock_tag}超买超卖提示"
        for ch in channels:
            try:
                ok = False
                if ch == "feishu":
                    url = preferences.get_feishu_webhook_url()
                    if not url:
                        continue
                    secret = preferences.get_feishu_webhook_secret()
                    ok = webhook_adapter.send_feishu_card(url, title, "", body, secret)
                elif ch == "wecom":
                    url = preferences.get_wecom_webhook_url()
                    if not url:
                        continue
                    ok = webhook_adapter.send_wecom_markdown(url, title, body)
                delivered = delivered or bool(ok)
            except Exception as e:
                logger.warning("overbought_oversold push via %s failed: %s", ch, e)
    except Exception as e:
        logger.warning("overbought_oversold push failed: %s", e)

    # 有渠道配置、有信号，但没有任何渠道送达 → 回滚闸门，下轮重推
    if pending and not delivered:
        _oo_push_gate.restore(snap)
        logger.warning(
            "overbought_oversold gate rolled back: no channel delivered %d signal(s)",
            len(pending),
        )
