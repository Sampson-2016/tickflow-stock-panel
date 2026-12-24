"""免费实时行情分时存储 — 按交易日落盘 parquet，自动清理 N 日外的目录。

设计要点 (与 CONTRIBUTING.md 第 6 节缓存与性能要求一致):
  - 按 trade_date 分目录，跨日清理：data/user_data/free_realtime/{kind}/{YYYY-MM-DD}/{symbol}.parquet
  - kind ∈ {"real", "mock"}：mock 与真实落盘完全隔离（避免 mock 污染历史）
  - 单标的单日 parquet，append 模式（按 ts_ms 去重 + 排序）
  - 保留 N 日（默认 7），清理在每轮落盘前惰性触发
  - 进程内最新窗口缓存：每个标的保留最近 N 个点，避免每次落盘都全量读盘
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

from app.data_providers.free_realtime.schemas import (
    FREE_REALTIME_COLUMNS,
    FREE_REALTIME_SCHEMA,
    empty_realtime_df,
)
from app.markets import CN_TZ


def _today_cn() -> date:
    """交易日口径统一用 Asia/Shanghai，避免非 CST 时区服务器跨午夜取错「今日」。"""
    return datetime.now(CN_TZ).date()

logger = logging.getLogger(__name__)

# 默认保留天数（与项目既有 daily parquet 同口径，避免无限堆积）
DEFAULT_RETENTION_DAYS = 7
# 进程内窗口：单标的最多缓存最近 N 个点，超出后从头部丢弃
_IN_MEMORY_WINDOW = 240


def _root(data_dir: Path, kind: str) -> Path:
    return data_dir / "user_data" / "free_realtime" / kind


class RealtimeStore:
    """免费实时分时数据落盘 + 进程内最新窗口缓存。

    线程安全：写盘与读盘共用 RLock，但所有 IO 在锁外执行（避免锁阻塞网络线程）。
    实际实现：内存窗口用锁保护；落盘动作在锁内收集 row，锁外 append 写盘。
    """

    def __init__(
        self,
        data_dir: Path,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._retention_days = max(1, int(retention_days))
        # kind -> symbol -> deque[row dict]
        self._buffers: dict[str, dict[str, deque[dict]]] = {"real": {}, "mock": {}}
        # 延迟落盘缓冲: kind -> symbol -> rows (高速 mock 回放批量 flush, 避免每 tick 重写 parquet)
        self._pending: dict[str, dict[str, list[dict]]] = {"real": {}, "mock": {}}
        self._lock = threading.RLock()
        # parquet 读改写互斥: 调度器实时落盘与历史分时补全可能并发写同一文件
        self._io_lock = threading.Lock()
        # 已落盘的 (kind, trade_date, symbol) 集合，避免重复检查文件存在
        self._touched: set[tuple[str, str, str]] = set()

    # ── 写入 ───────────────────────────────────────────────
    def append(self, df: pl.DataFrame, kind: str = "real", *, defer: bool = False) -> None:
        """把一批实时报价落到内存窗口 + parquet。

        df 必须符合 FREE_REALTIME_SCHEMA。空 DataFrame 直接返回。
        defer=True 时仅暂存待落盘（需调用 flush），用于高速 mock 回放批量合并写盘。
        """
        if df.is_empty():
            return
        if kind not in self._buffers:
            logger.warning("unknown free_realtime kind: %s (drop)", kind)
            return
        # 收集 row → 落盘；锁内仅操作内存窗口
        rows_by_symbol: dict[str, list[dict]] = {}
        with self._lock:
            buf = self._buffers[kind]
            for row in df.iter_rows(named=True):
                sym = str(row.get("symbol") or "")
                if not sym:
                    continue
                dq = buf.setdefault(sym, deque(maxlen=_IN_MEMORY_WINDOW))
                # 同分钟去重：最后一分钟覆盖前一条（保持点稀疏）
                ts_ms = int(row.get("ts_ms") or 0)
                if dq and ts_ms > 0 and dq[-1].get("ts_ms", 0) // 60000 == ts_ms // 60000:
                    dq[-1] = dict(row)
                else:
                    dq.append(dict(row))
                rows_by_symbol.setdefault(sym, []).append(dict(row))

        if defer:
            with self._lock:
                pend = self._pending[kind]
                for sym, rows in rows_by_symbol.items():
                    pend.setdefault(sym, []).extend(rows)
            return

        # 锁外落盘（每标的一文件）
        for sym, rows in rows_by_symbol.items():
            self._flush_to_parquet(rows, sym, kind)

    def flush(self, kind: str = "real", symbol: str | None = None) -> None:
        """把 defer 暂存的行批量落盘。"""
        if kind not in self._pending:
            return
        with self._lock:
            pend = self._pending[kind]
            if symbol is not None:
                rows = pend.pop(symbol, None)
                items = [(symbol, rows)] if rows else []
            else:
                items = list(pend.items())
                pend.clear()
        for sym, rows in items:
            self._flush_to_parquet(rows, sym, kind)

    def _flush_to_parquet(self, rows: list[dict], symbol: str, kind: str) -> None:
        # 混合市场批次可能落在不同交易日（美股按美东交易日、A/港股按北京日期），逐日分组落盘
        by_date: dict[str, list[dict]] = {}
        for row in rows:
            d = row.get("trade_date")
            if d:
                by_date.setdefault(str(d), []).append(row)
        with self._io_lock:
            for trade_date, day_rows in by_date.items():
                try:
                    day_dir = _root(self._data_dir, kind) / trade_date
                    day_dir.mkdir(parents=True, exist_ok=True)
                    path = day_dir / f"{symbol}.parquet"
                    new_df = pl.DataFrame(day_rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)
                    if path.exists():
                        # 读取已有 + 合并 + 按 ts_ms 去重 + 排序
                        old = pl.read_parquet(path)
                        merged = pl.concat([old, new_df]).unique(
                            subset=["symbol", "ts_ms"], keep="last"
                        ).sort("ts_ms")
                        merged.write_parquet(path)
                    else:
                        new_df.write_parquet(path)
                except Exception as e:
                    logger.warning("free_realtime flush failed kind=%s sym=%s: %s", kind, symbol, e)

    def merge_history(self, df: pl.DataFrame, kind: str = "real") -> int:
        """把历史分时补全行合并进已落盘 parquet（不写内存窗口；已有实时行优先）。

        盘中新加入的标的只有加入后的 tick，历史分钟补全行时间戳更早：
          - 只合并进磁盘，避免污染内存「最新窗口」的尾部去重逻辑；
          - 与已有行同 (symbol, ts_ms) 时保留已有实时行 (keep="last")。
        返回实际新增的行数。
        """
        if df.is_empty():
            return 0
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in df.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            td = row.get("trade_date")
            if not sym or not td:
                continue
            groups.setdefault((str(td), sym), []).append(row)
        added = 0
        with self._io_lock:
            for (trade_date, symbol), rows in groups.items():
                try:
                    day_dir = _root(self._data_dir, kind) / trade_date
                    day_dir.mkdir(parents=True, exist_ok=True)
                    path = day_dir / f"{symbol}.parquet"
                    new_df = pl.DataFrame(rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)
                    if path.exists():
                        old = pl.read_parquet(path)
                        old_n = old.height
                        # new 在前 old 在后 → 冲突时 keep="last" 保留已有实时行
                        merged = pl.concat([new_df, old]).unique(
                            subset=["symbol", "ts_ms"], keep="last"
                        ).sort("ts_ms")
                        if merged.height != old_n:
                            merged.write_parquet(path)
                            added += merged.height - old_n
                    else:
                        new_df.sort("ts_ms").write_parquet(path)
                        added += new_df.height
                except Exception as e:
                    logger.warning(
                        "free_realtime merge_history failed kind=%s sym=%s: %s",
                        kind, symbol, e,
                    )
        return added

    # ── 读取 ───────────────────────────────────────────────
    def list_today(self, symbol: str, kind: str = "real") -> pl.DataFrame:
        """读取某标的当日内存窗口。"""
        with self._lock:
            dq = self._buffers.get(kind, {}).get(symbol)
            if not dq:
                return empty_realtime_df()
            return pl.DataFrame(list(dq), schema=FREE_REALTIME_SCHEMA).select(
                FREE_REALTIME_COLUMNS
            )

    def list_day(self, symbol: str, trade_date: date, kind: str = "real") -> pl.DataFrame:
        """读取某标的某交易日的全部 parquet 数据 + 内存窗口合并。"""
        path = _root(self._data_dir, kind) / str(trade_date) / f"{symbol}.parquet"
        disk_df: pl.DataFrame
        if path.exists():
            try:
                disk_df = pl.read_parquet(path)
            except Exception as e:
                logger.warning("free_realtime read parquet failed %s: %s", path, e)
                disk_df = empty_realtime_df()
        else:
            disk_df = empty_realtime_df()
        target = str(trade_date)
        with self._lock:
            dq = self._buffers.get(kind, {}).get(symbol)
            # 只并入属于查询日的内存行: 否则 mock 回放历史日时按「今日」查询,
            # 会把回放日内存窗口(cap 240 分钟)误并入今日, 既标错日期又丢磁盘全日数据
            mem_rows = (
                [r for r in dq if str(r.get("trade_date")) == target]
                if dq else []
            )
        if not mem_rows:
            return disk_df.select(FREE_REALTIME_COLUMNS) if not disk_df.is_empty() else empty_realtime_df()
        mem_df = pl.DataFrame(mem_rows, schema=FREE_REALTIME_SCHEMA).select(FREE_REALTIME_COLUMNS)
        if disk_df.is_empty():
            return mem_df
        merged = pl.concat([disk_df, mem_df]).unique(subset=["symbol", "ts_ms"], keep="last").sort("ts_ms")
        return merged.select(FREE_REALTIME_COLUMNS)

    def latest_day_with_data(
        self, symbol: str, kind: str = "real", before: date | None = None
    ) -> date | None:
        """磁盘上最近一个有该标的数据的交易日 (≤ before, 缺省今日)。

        用于「当日无数据时回退」: mock 回放的 tick 落在回放日目录 (trade_date=
        replay_date), /intraday 按今日查不到时, 用它找到回放日 —
        后端重启/前端刷新后分时图仍能显示回放数据, 不再依赖内存窗口。
        只扫目录名 (不读 parquet), 开销可忽略。
        """
        root = _root(self._data_dir, kind)
        if not root.exists():
            return None
        limit = before or _today_cn()
        best: date | None = None
        for sub in root.iterdir():
            if not sub.is_dir():
                continue
            try:
                d = date.fromisoformat(sub.name)
            except ValueError:
                continue
            if d > limit:
                continue
            if (sub / f"{symbol}.parquet").exists() and (best is None or d > best):
                best = d
        return best

    def available_days(
        self, symbol: str, kind: str = "real", limit: date | None = None
    ) -> list[date]:
        """该标的有数据的交易日（磁盘分区 + 内存窗口），升序。

        limit: 只取 ≤ 该日期的分区（按市场交易日口径传入，美股为 ET 04:00 日界）。
        """
        days: set[date] = set()
        root = _root(self._data_dir, kind)
        if root.exists():
            for sub in root.iterdir():
                if not sub.is_dir():
                    continue
                try:
                    d = date.fromisoformat(sub.name)
                except ValueError:
                    continue
                if limit is not None and d > limit:
                    continue
                if (sub / f"{symbol}.parquet").exists() or (sub / f"{symbol}.parquet.tmp").exists():
                    days.add(d)
        with self._lock:
            dq = self._buffers.get(kind, {}).get(symbol)
            rows = list(dq) if dq else []
        for r in rows:
            try:
                d = date.fromisoformat(str(r.get("trade_date")))
            except ValueError:
                continue
            if limit is not None and d > limit:
                continue
            days.add(d)
        return sorted(days)

    def list_last_days(
        self, symbol: str, n: int = 2, kind: str = "real", end: date | None = None
    ) -> tuple[pl.DataFrame, list[date]]:
        """取该标的最近 N 个有数据的交易日（按分区而非自然日回溯，跨周末也连续）。

        返回 (合并后的 ticks, 实际命中的交易日升序列表)。
        """
        days = self.available_days(symbol, kind, limit=end)[-max(1, int(n)):]
        parts: list[pl.DataFrame] = []
        hit: list[date] = []
        for d in days:
            df = self.list_day(symbol, d, kind=kind)
            if not df.is_empty():
                parts.append(df)
                hit.append(d)
        if not parts:
            return empty_realtime_df(), hit
        merged = pl.concat(parts).unique(subset=["symbol", "ts_ms"], keep="last").sort("ts_ms")
        return merged.select(FREE_REALTIME_COLUMNS), hit

    def list_recent_days(
        self, symbol: str, days: int = 1, kind: str = "real"
    ) -> pl.DataFrame:
        """读取最近 N 个交易日的合并数据（用于前端分时图与回看）。"""
        if days <= 0:
            return empty_realtime_df()
        today = _today_cn()
        parts: list[pl.DataFrame] = []
        for i in range(days):
            d = today - timedelta(days=i)
            df = self.list_day(symbol, d, kind=kind)
            if not df.is_empty():
                parts.append(df)
        if not parts:
            return empty_realtime_df()
        return pl.concat(parts).sort("ts_ms").select(FREE_REALTIME_COLUMNS)

    # ── 清理 ───────────────────────────────────────────────
    def prune(self, *, now_date: date | None = None) -> int:
        """惰性清理：删除超过 retention_days 的交易日目录。返回已删除的目录数。"""
        now_date = now_date or _today_cn()
        cutoff = now_date - timedelta(days=self._retention_days)
        removed = 0
        for kind in ("real", "mock"):
            root = _root(self._data_dir, kind)
            if not root.exists():
                continue
            for sub in root.iterdir():
                if not sub.is_dir():
                    continue
                try:
                    d = date.fromisoformat(sub.name)
                except ValueError:
                    continue
                if d < cutoff:
                    try:
                        # rmtree 风险控制：仅删 free_realtime 子目录
                        import shutil

                        shutil.rmtree(sub)
                        removed += 1
                    except Exception as e:
                        logger.warning("free_realtime prune %s failed: %s", sub, e)
        return removed

    def clear_kind(self, kind: str) -> int:
        """一键清空某 kind 的所有落盘 + 内存缓冲（测试页用）。"""
        if kind not in ("real", "mock"):
            return 0
        removed = 0
        with self._lock:
            self._buffers[kind].clear()
            self._pending[kind].clear()
        root = _root(self._data_dir, kind)
        if root.exists():
            try:
                import shutil

                for sub in list(root.iterdir()):
                    if sub.is_dir():
                        shutil.rmtree(sub)
                        removed += 1
                    elif sub.is_file():
                        sub.unlink()
                        removed += 1
            except Exception as e:
                logger.warning("free_realtime clear_kind %s failed: %s", kind, e)
        return removed

    def stats(self) -> dict:
        """给 /api/free-realtime/status 返回存储概览。"""
        sizes: dict[str, int] = {}
        for kind in ("real", "mock"):
            root = _root(self._data_dir, kind)
            cnt = 0
            if root.exists():
                for _ in root.rglob("*.parquet"):
                    cnt += 1
            with self._lock:
                buf_count = sum(len(buf) for buf in self._buffers[kind].values())
            sizes[kind] = cnt
            sizes[f"{kind}_in_memory"] = buf_count
        return {
            "retention_days": self._retention_days,
            "files": sizes,
        }
