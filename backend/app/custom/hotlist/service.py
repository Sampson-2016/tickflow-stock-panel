"""热榜服务: 抓取编排、缓存、降级与落盘。

行为约定:

* 单个榜单失败只影响该榜, 其余照常聚合, 失败原因写进 ``errors`` 显式展示;
* 全部榜单失败时**不返回空快照** —— 有上一份有效数据就返回它并标 ``stale``,
  没有则抛 :class:`HotListUnavailableError`(API 层转 503);
* 缓存按 mode 独立, ``force`` 可绕过; 命中缓存不会重复打源站;
* mock 与真实快照落在 ``<data_dir>/hotlist/<mode>/snapshot.json``, 物理隔离;
* 失败注入按次数消耗, 供人工测试台验证降级路径。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from app.custom.hotlist.mock_data import MockGateway
from app.custom.hotlist.model import HotList, PlateItem, build_snapshot
from app.custom.hotlist.sources import LIST_SPECS, HotListFetchError, ListSpec

logger = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_TTL_SECONDS = 300.0
PLATES_KEY = "plates"
PLATES_NAME = "同花顺概念板块榜"
MODES: tuple[str, ...] = ("live", "mock")


class HotListUnavailableError(RuntimeError):
    """所有榜单都不可用, 且没有可回退的上一份快照。"""

    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class HotListGateway(Protocol):
    async def fetch_list(self, spec: ListSpec) -> HotList: ...

    async def fetch_plates(self) -> list[PlateItem]: ...


def _now_text() -> str:
    return datetime.now(tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


class HotListService:
    def __init__(
        self,
        gateway: HotListGateway,
        *,
        mock_gateway: HotListGateway | None = None,
        data_dir: Path | str | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gateways: dict[str, HotListGateway] = {
            "live": gateway,
            "mock": mock_gateway or MockGateway(),
        }
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._ttl = self._validate_ttl(ttl_seconds)
        self._clock = clock
        self._cache: dict[str, dict] = {}
        self._locks = {mode: asyncio.Lock() for mode in MODES}
        self._injected: dict[str, int] = {}
        #: 每个榜单最近一次成功抓取的结果与时间, 用于单榜失败时沿用(显式标记)。
        self._last_lists: dict[str, dict[str, tuple[HotList, str]]] = {mode: {} for mode in MODES}
        self._last_plates: dict[str, tuple[list[PlateItem], str]] = {}

    # ── 配置与测试台 ──────────────────────────────────────────────────

    def configure(
        self, *, data_dir: Path | str | None = None, ttl_seconds: float | None = None
    ) -> None:
        if data_dir is not None:
            self._data_dir = Path(data_dir)
        if ttl_seconds is not None:
            self._ttl = self._validate_ttl(ttl_seconds)

    def set_ttl(self, ttl_seconds: float) -> dict:
        self._ttl = self._validate_ttl(ttl_seconds)
        return {"ttl_seconds": self._ttl}

    def inject_failures(self, source: str, times: int) -> dict:
        """让指定榜单接下来 ``times`` 次抓取必定失败。``times=0`` 表示清除。"""
        valid = {spec.key for spec in LIST_SPECS} | {PLATES_KEY}
        if source not in valid:
            raise ValueError(f"未知数据源: {source}; 可选: {', '.join(sorted(valid))}")
        if times < 0:
            raise ValueError("times 不能为负")
        if times == 0:
            self._injected.pop(source, None)
        else:
            self._injected[source] = int(times)
        return dict(self._injected)

    def status(self) -> dict:
        def _mode_info(mode: str) -> dict:
            entry = self._cache.get(mode)
            return {
                "cached": entry is not None and self._clock() - entry["at"] < self._ttl,
                "generated_at": entry["payload"]["generated_at"] if entry else None,
                "stale": bool(entry["payload"].get("stale")) if entry else False,
            }

        return {
            "ttl_seconds": self._ttl,
            "injected": dict(self._injected),
            "live": _mode_info("live"),
            "mock": _mode_info("mock"),
        }

    def clear(self, mode: str | None = None) -> dict:
        """清缓存与落盘。``mode=None`` 表示两种模式都清。"""
        if mode is not None and mode not in self._gateways:
            raise ValueError(f"unknown mode: {mode}")
        modes = MODES if mode is None else (mode,)
        for target in modes:
            self._cache.pop(target, None)
            self._last_lists[target] = {}
            self._last_plates.pop(target, None)
            if self._data_dir is not None:
                directory = self._data_dir / "hotlist" / target
                if directory.exists():
                    shutil.rmtree(directory, ignore_errors=True)
        return {"cleared": list(modes), "injected": dict(self._injected)}

    # ── 快照 ──────────────────────────────────────────────────────────

    async def snapshot(self, *, mode: str = "live", force: bool = False) -> dict:
        if mode not in self._gateways:
            raise ValueError(f"unknown mode: {mode}")
        if not force:
            fresh = self._fresh(mode)
            if fresh is not None:
                return {**fresh, "cached": True}

        async with self._locks[mode]:
            if not force:
                fresh = self._fresh(mode)
                if fresh is not None:
                    return {**fresh, "cached": True}
            try:
                payload = await self._build(mode)
            except HotListUnavailableError as exc:
                fallback = self._fallback(mode, exc.errors)
                if fallback is None:
                    raise
                payload = fallback
            self._cache[mode] = {"payload": payload, "at": self._clock()}
            if not payload.get("stale"):
                self._persist(mode, payload)
            return dict(payload)

    async def _build(self, mode: str) -> dict:
        gateway = self._gateways[mode]
        previous = self._last_lists[mode]
        fetched_at = _now_text()
        results = await asyncio.gather(
            *(self._fetch_one(gateway, spec) for spec in LIST_SPECS), return_exceptions=True
        )

        lists: list[HotList] = []
        fresh: dict[str, tuple[HotList, str]] = {}
        reused: list[str] = []
        errors: list[dict] = []
        for spec, result in zip(LIST_SPECS, results, strict=True):
            if isinstance(result, BaseException):
                errors.append({"key": spec.key, "name": spec.name, "message": str(result)})
                last_good = previous.get(spec.key)
                if last_good is not None:
                    lists.append(last_good[0])
                    reused.append(spec.key)
            else:
                lists.append(result)
                fresh[spec.key] = (result, fetched_at)

        plates: list[PlateItem] = []
        plates_reused = False
        try:
            self._consume_injection(PLATES_KEY)
            plates = await gateway.fetch_plates()
            self._last_plates[mode] = (plates, fetched_at)
        except Exception as exc:  # 单源失败必须隔离, 不能影响榜单聚合
            errors.append({"key": PLATES_KEY, "name": PLATES_NAME, "message": str(exc)})
            last_plates = self._last_plates.get(mode)
            if last_plates is not None:
                plates = last_plates[0]
                plates_reused = True

        if fresh:
            self._last_lists[mode] = {**previous, **fresh}

        drain = getattr(gateway, "drain_warnings", None)
        if callable(drain):
            errors.extend(drain())

        if not lists:
            raise HotListUnavailableError(
                "所有热榜数据源均不可用: " + "; ".join(e["message"] for e in errors),
                errors=errors,
            )

        snapshot = build_snapshot(lists, plates, generated_at=fetched_at)
        tracked = self._last_lists[mode]
        for entry in snapshot["lists"]:
            meta = tracked.get(entry["key"])
            entry["fetched_at"] = meta[1] if meta else fetched_at
            entry["reused"] = entry["key"] in reused

        return {
            "mode": mode,
            "cached": False,
            "stale": bool(reused) or plates_reused,
            "reused": reused,
            "plates_reused": plates_reused,
            **snapshot,
            "errors": errors,
        }

    async def _fetch_one(self, gateway: HotListGateway, spec: ListSpec) -> HotList:
        self._consume_injection(spec.key)
        return await gateway.fetch_list(spec)

    def _consume_injection(self, source: str) -> None:
        remaining = self._injected.get(source, 0)
        if remaining <= 0:
            return
        if remaining == 1:
            self._injected.pop(source, None)
        else:
            self._injected[source] = remaining - 1
        raise HotListFetchError("人工注入失败(测试台)")

    def _fresh(self, mode: str) -> dict | None:
        entry = self._cache.get(mode)
        if entry is None or self._clock() - entry["at"] >= self._ttl:
            return None
        return entry["payload"]

    def _fallback(self, mode: str, errors: list[dict]) -> dict | None:
        entry = self._cache.get(mode)
        base = entry["payload"] if entry is not None else self._load_persisted(mode)
        if base is None:
            return None
        return {**base, "stale": True, "cached": False, "errors": errors}

    # ── 落盘 ──────────────────────────────────────────────────────────

    def _snapshot_path(self, mode: str) -> Path | None:
        if self._data_dir is None:
            return None
        return self._data_dir / "hotlist" / mode / "snapshot.json"

    def _persist(self, mode: str, payload: dict) -> None:
        path = self._snapshot_path(mode)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("hotlist snapshot persist failed (%s): %s", mode, exc)

    def _load_persisted(self, mode: str) -> dict | None:
        path = self._snapshot_path(mode)
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("hotlist snapshot load failed (%s): %s", mode, exc)
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _validate_ttl(ttl_seconds: float) -> float:
        value = float(ttl_seconds)
        if value <= 0:
            raise ValueError("ttl_seconds 必须为正数")
        return value
