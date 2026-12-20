"""人气榜汇总 —— 多源热榜聚合的二开扩展(L2)。

落在 ``backend/app/custom/``, 由 :mod:`app.extensions.loader` 自动发现, 不改核心文件。
路由前缀 ``/api/custom/hotlist``, 与核心路由无冲突; 加载失败只禁用本扩展。

数据源: 同花顺人气榜(24h / 1h)、东方财富人气榜、雪球热股榜、同花顺概念板块榜。
东财人气榜只有代码与名次, 名称/涨跌幅复用项目「A股免费实时行情」的东财源补全。
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.custom.hotlist.live import LiveGateway
from app.custom.hotlist.service import HotListService, HotListUnavailableError
from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtensionContext,
)

EXTENSION_ID = "hotlist.aggregator"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

Mode = Literal["live", "mock"]

_service: HotListService | None = None


def get_service() -> HotListService:
    global _service
    if _service is None:
        _service = HotListService(LiveGateway())
    return _service


class InjectBody(BaseModel):
    source: str
    times: int = Field(ge=0, le=100)


class TtlBody(BaseModel):
    ttl_seconds: float = Field(gt=0, le=86400)


class ClearBody(BaseModel):
    mode: Mode | None = None


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/custom/hotlist", tags=["custom-hotlist"])

    @router.get("/snapshot")
    async def snapshot(mode: Mode = "live", force: bool = False) -> dict:
        try:
            return await get_service().snapshot(mode=mode, force=force)
        except HotListUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/status")
    async def status() -> dict:
        return get_service().status()

    @router.post("/test/inject")
    async def inject(body: InjectBody) -> dict:
        try:
            return get_service().inject_failures(body.source, body.times)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/test/ttl")
    async def ttl(body: TtlBody) -> dict:
        return get_service().set_ttl(body.ttl_seconds)

    @router.post("/test/clear")
    async def clear(body: ClearBody) -> dict:
        try:
            return get_service().clear(body.mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.include_router(build_router())


def startup(context: ExtensionContext) -> None:
    """核心数据层就绪后拿到数据目录, 用于快照落盘。"""
    get_service().configure(data_dir=context.data_dir)
