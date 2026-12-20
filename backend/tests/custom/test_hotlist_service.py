"""热榜服务的降级、缓存与测试台隔离行为。

服务必须:
- 单源失败只影响该榜, 其余榜单照常聚合, 并在 ``errors`` 里显式列出;
- 全部失败时不能返回空快照 —— 有上一份有效数据就返回它并标 ``stale``;
- 缓存命中不重复打源站, ``force`` 可绕过;
- mock 与真实快照物理隔离落盘, 清除互不影响;
- 失败注入按次数消耗, 用完后自动恢复。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.custom.hotlist.model import HotList, HotListItem, PlateItem
from app.custom.hotlist.service import HotListService, HotListUnavailableError
from app.custom.hotlist.sources import LIST_SPECS, HotListFetchError, ListSpec


def item(rank: int, symbol: str, pct: float | None = None) -> HotListItem:
    return HotListItem(rank=rank, symbol=symbol, name=symbol, change_pct=pct)


class FakeGateway:
    """可控网关: 记录调用次数, 可指定某榜单抛错。"""

    def __init__(self, *, fail_keys: set[str] | None = None, fail_plates: bool = False) -> None:
        self.calls: list[str] = []
        self.fail_keys = fail_keys or set()
        self.fail_plates = fail_plates

    async def fetch_list(self, spec: ListSpec) -> HotList:
        self.calls.append(spec.key)
        if spec.key in self.fail_keys:
            raise HotListFetchError(f"{spec.key} 挂了")
        return HotList(
            key=spec.key,
            name=spec.name,
            source=spec.source,
            weight=spec.weight,
            items=(item(1, f"{spec.key}_top", 0.01), item(2, f"{spec.key}_second", -0.02)),
        )

    async def fetch_plates(self) -> list[PlateItem]:
        self.calls.append("plates")
        if self.fail_plates:
            raise HotListFetchError("板块榜挂了")
        return [PlateItem(rank=1, code="885894", name="海南自贸区", change_pct=0.0477)]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_service(tmp_path: Path, gateway: FakeGateway, **kw) -> HotListService:
    return HotListService(gateway, mock_gateway=gateway, data_dir=tmp_path, **kw)


# ── 部分失败 ──────────────────────────────────────────────────────────


async def test_single_source_failure_keeps_other_lists_and_is_reported(tmp_path: Path) -> None:
    gateway = FakeGateway(fail_keys={"xq"})
    service = make_service(tmp_path, gateway)

    snapshot = await service.snapshot(mode="live")

    assert [entry["key"] for entry in snapshot["lists"]] == ["ths_h24", "ths_h1", "em"]
    assert snapshot["stats"]["list_count"] == 3
    assert [e["key"] for e in snapshot["errors"]] == ["xq"]
    assert "挂了" in snapshot["errors"][0]["message"]


async def test_plate_failure_does_not_block_stock_lists(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway(fail_plates=True))

    snapshot = await service.snapshot(mode="live")

    assert snapshot["plates"] == []
    assert [e["key"] for e in snapshot["errors"]] == ["plates"]
    assert snapshot["stats"]["list_count"] == 4


async def test_all_lists_failed_raises_instead_of_returning_empty(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway(fail_keys={spec.key for spec in LIST_SPECS}))

    with pytest.raises(HotListUnavailableError):
        await service.snapshot(mode="live")


async def test_all_lists_failed_reuses_last_good_lists_and_marks_stale(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)
    first = await service.snapshot(mode="live")

    gateway.fail_keys = {spec.key for spec in LIST_SPECS}
    stale = await service.snapshot(mode="live", force=True)

    assert stale["stale"] is True
    assert stale["reused"] == [spec.key for spec in LIST_SPECS]
    assert [e["key"] for e in stale["errors"]] == [spec.key for spec in LIST_SPECS]
    assert stale["stats"]["list_count"] == 4
    assert all(entry["reused"] for entry in stale["lists"])
    assert stale["lists"][0]["fetched_at"] == first["lists"][0]["fetched_at"]


async def test_failed_list_reuses_only_that_list(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)
    await service.snapshot(mode="live")

    gateway.fail_keys = {"xq"}
    snapshot = await service.snapshot(mode="live", force=True)

    assert snapshot["stats"]["list_count"] == 4
    assert snapshot["reused"] == ["xq"]
    assert snapshot["stale"] is True
    assert [e["key"] for e in snapshot["errors"]] == ["xq"]
    assert [e["key"] for e in snapshot["lists"] if e["reused"]] == ["xq"]


async def test_clear_drops_reusable_data(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)
    await service.snapshot(mode="live")

    service.clear(mode="live")
    gateway.fail_keys = {"xq"}
    snapshot = await service.snapshot(mode="live")

    assert snapshot["reused"] == []
    assert snapshot["stats"]["list_count"] == 3


# ── 缓存 ──────────────────────────────────────────────────────────────


async def test_cache_hit_does_not_refetch(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)

    first = await service.snapshot(mode="live")
    second = await service.snapshot(mode="live")

    assert gateway.calls.count("ths_h24") == 1
    assert second["cached"] is True
    assert first["cached"] is False


async def test_cache_expires_after_ttl(tmp_path: Path) -> None:
    gateway = FakeGateway()
    clock = Clock()
    service = make_service(tmp_path, gateway, ttl_seconds=300.0, clock=clock)

    await service.snapshot(mode="live")
    clock.advance(299.0)
    await service.snapshot(mode="live")
    clock.advance(2.0)
    await service.snapshot(mode="live")

    assert gateway.calls.count("ths_h24") == 2


async def test_force_bypasses_cache(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)

    await service.snapshot(mode="live")
    refreshed = await service.snapshot(mode="live", force=True)

    assert gateway.calls.count("ths_h24") == 2
    assert refreshed["cached"] is False


async def test_live_and_mock_caches_are_independent(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)

    await service.snapshot(mode="live")
    await service.snapshot(mode="mock")

    assert gateway.calls.count("ths_h24") == 2
    assert (tmp_path / "hotlist" / "live" / "snapshot.json").exists()
    assert (tmp_path / "hotlist" / "mock" / "snapshot.json").exists()


# ── 落盘隔离与清除 ────────────────────────────────────────────────────


async def test_persisted_snapshots_are_isolated_by_mode(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway())

    await service.snapshot(mode="live")
    await service.snapshot(mode="mock")
    live = json.loads((tmp_path / "hotlist" / "live" / "snapshot.json").read_text("utf-8"))
    mock = json.loads((tmp_path / "hotlist" / "mock" / "snapshot.json").read_text("utf-8"))

    assert live["mode"] == "live"
    assert mock["mode"] == "mock"


async def test_clear_mock_keeps_live_snapshot_and_cache(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)
    await service.snapshot(mode="live")
    await service.snapshot(mode="mock")

    service.clear(mode="mock")
    await service.snapshot(mode="live")

    assert not (tmp_path / "hotlist" / "mock" / "snapshot.json").exists()
    assert (tmp_path / "hotlist" / "live" / "snapshot.json").exists()
    assert gateway.calls.count("ths_h24") == 2  # live 命中缓存, 只有 mock 重新抓


async def test_clear_all_removes_both_modes(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway())
    await service.snapshot(mode="live")
    await service.snapshot(mode="mock")

    service.clear()

    assert not (tmp_path / "hotlist" / "live" / "snapshot.json").exists()
    assert not (tmp_path / "hotlist" / "mock" / "snapshot.json").exists()


async def test_snapshot_without_data_dir_still_works(tmp_path: Path) -> None:
    service = HotListService(FakeGateway(), mock_gateway=FakeGateway(), data_dir=None)

    snapshot = await service.snapshot(mode="live")

    assert snapshot["stats"]["list_count"] == 4


# ── 失败注入(测试台) ──────────────────────────────────────────────────


async def test_injected_failures_are_consumed_then_recover(tmp_path: Path) -> None:
    gateway = FakeGateway()
    service = make_service(tmp_path, gateway)

    service.inject_failures(source="em", times=3)
    for _ in range(3):
        snapshot = await service.snapshot(mode="live", force=True)
        assert [e["key"] for e in snapshot["errors"]] == ["em"]

    recovered = await service.snapshot(mode="live", force=True)

    assert recovered["errors"] == []
    assert service.status()["injected"] == {}


async def test_injecting_unknown_source_is_rejected(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway())

    with pytest.raises(ValueError):
        service.inject_failures(source="nope", times=1)


async def test_injected_failures_are_reported_in_status(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeGateway())

    service.inject_failures(source="plates", times=2)
    status = service.status()

    assert status["injected"] == {"plates": 2}


# ── 状态 ──────────────────────────────────────────────────────────────


async def test_status_reports_cache_and_ttl(tmp_path: Path) -> None:
    clock = Clock()
    service = make_service(tmp_path, FakeGateway(), ttl_seconds=120.0, clock=clock)

    empty = service.status()
    await service.snapshot(mode="live")
    filled = service.status()

    assert empty["live"]["cached"] is False
    assert filled["live"]["cached"] is True
    assert filled["ttl_seconds"] == 120.0
    assert filled["live"]["generated_at"] is not None
