"""涨停监控 API — 东财专题股池盘中实时数据。

GET /api/zt-pool?date=YYYYMMDD&pool=all|summary
  date  可选, 默认最近交易日 (非交易日自动回退)
  pool  可选, all=三池明细+概览 (默认); summary=只返回概览

口径与设计见 docs/zt-pool-monitor.md。
"""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Query

from app.services.zt_pool import get_zt_pool_service

router = APIRouter()

_DATE_RE = re.compile(r"^\d{8}$")


@router.get("/api/zt-pool")
def zt_pool(
    date: str | None = Query(None, description="YYYYMMDD, 默认最近交易日"),
    pool: str = Query("all", description="all=三池明细+概览; summary=仅概览"),
) -> dict:
    svc = get_zt_pool_service()
    if date:
        d = date.replace("-", "")
        if not _DATE_RE.match(d):
            raise HTTPException(status_code=400, detail="date 格式应为 YYYYMMDD")
        date = d
    try:
        payload = svc.fetch(date)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    if pool == "summary":
        return {
            "as_of": payload["as_of"],
            "fetched_at": payload["fetched_at"],
            "is_trading_time": payload["is_trading_time"],
            "degraded": payload["degraded"],
            "failed_pools": payload["failed_pools"],
            "summary": payload["summary"],
        }
    return payload
