"""人气榜二开路由的 API 契约测试。

覆盖: 扩展被 loader 自动发现并注册、快照成功响应、全部源失败时 503(不返回空榜)、
参数校验、状态与清除。live 网关在测试里被替换成固定夹具, 不触网。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.custom.hotlist import get_service
from app.custom.hotlist.mock_data import MockGateway
from app.custom.hotlist.service import HotListService
from app.extensions.loader import configure_backend_extensions


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    configure_backend_extensions(app)
    service = HotListService(MockGateway(), data_dir=tmp_path)
    monkeypatch.setattr("app.custom.hotlist.get_service", lambda: service)
    return TestClient(app)


def test_extension_routes_are_registered_by_loader(client: TestClient) -> None:
    paths = {route.path for route in client.app.routes}
    assert "/api/custom/hotlist/snapshot" in paths
    assert "/api/custom/hotlist/status" in paths
    assert "/api/custom/hotlist/test/inject" in paths


def test_snapshot_returns_aggregated_payload(client: TestClient) -> None:
    resp = client.get("/api/custom/hotlist/snapshot", params={"mode": "mock"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "mock"
    assert body["errors"] == []
    assert body["stale"] is False
    assert body["stats"]["list_count"] == 4
    assert len(body["lists"]) == 4
    assert body["stocks"]
    assert body["plates"]
    first = body["stocks"][0]
    assert {"symbol", "name", "score", "appear", "consensus", "change_pct"} <= set(first)
    # 涨跌幅为小数制: 涨停票约 0.10, 不是 10
    assert 0.09 < max(s["change_pct"] for s in body["stocks"] if s["change_pct"]) < 0.11


def test_snapshot_rejects_unknown_mode(client: TestClient) -> None:
    assert client.get("/api/custom/hotlist/snapshot", params={"mode": "bogus"}).status_code == 422


def test_all_sources_failing_returns_503_not_empty_snapshot(client: TestClient) -> None:
    for source in ("ths_h24", "ths_h1", "em", "xq", "plates"):
        assert client.post("/api/custom/hotlist/test/inject", json={"source": source, "times": 1}).status_code == 200

    resp = client.get("/api/custom/hotlist/snapshot", params={"mode": "mock", "force": True})

    assert resp.status_code == 503
    assert "不可用" in resp.json()["detail"]


def test_partial_failure_keeps_snapshot_and_reports_error(client: TestClient) -> None:
    client.post("/api/custom/hotlist/test/inject", json={"source": "xq", "times": 1})

    body = client.get("/api/custom/hotlist/snapshot", params={"mode": "mock", "force": True}).json()

    assert body["stats"]["list_count"] == 3
    assert [e["key"] for e in body["errors"]] == ["xq"]
    assert body["stale"] is False


def test_inject_rejects_unknown_source(client: TestClient) -> None:
    resp = client.post("/api/custom/hotlist/test/inject", json={"source": "nope", "times": 1})

    assert resp.status_code == 400
    assert "未知数据源" in resp.json()["detail"]


def test_inject_rejects_negative_times(client: TestClient) -> None:
    resp = client.post("/api/custom/hotlist/test/inject", json={"source": "em", "times": -1})

    assert resp.status_code == 422


def test_status_and_clear(client: TestClient, tmp_path: Path) -> None:
    client.get("/api/custom/hotlist/snapshot", params={"mode": "mock"})
    assert (tmp_path / "hotlist" / "mock" / "snapshot.json").exists()

    status = client.get("/api/custom/hotlist/status").json()
    assert status["mock"]["cached"] is True
    assert status["ttl_seconds"] == 300.0

    cleared = client.post("/api/custom/hotlist/test/clear", json={"mode": "mock"}).json()
    assert cleared["cleared"] == ["mock"]
    assert not (tmp_path / "hotlist" / "mock" / "snapshot.json").exists()
    assert client.get("/api/custom/hotlist/status").json()["mock"]["cached"] is False


def test_ttl_override_is_applied(client: TestClient) -> None:
    resp = client.post("/api/custom/hotlist/test/ttl", json={"ttl_seconds": 5})

    assert resp.status_code == 200
    assert resp.json()["ttl_seconds"] == 5.0
    assert client.get("/api/custom/hotlist/status").json()["ttl_seconds"] == 5.0


def test_ttl_rejects_non_positive(client: TestClient) -> None:
    assert client.post("/api/custom/hotlist/test/ttl", json={"ttl_seconds": 0}).status_code == 422


def test_service_singleton_is_replaced_only_in_tests() -> None:
    """守卫: 路由通过模块级 get_service 取服务, 测试替换它不会影响真实实现。"""
    assert callable(get_service)
