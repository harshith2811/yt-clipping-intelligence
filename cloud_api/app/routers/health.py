"""Liveness and readiness probes."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..deps import pool_of

router = APIRouter(prefix="/api/v1/health", tags=["health"])

SERVICE_VERSION = "3.1.0"


@router.get("")
async def liveness() -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "ytc-cloud-api", "version": SERVICE_VERSION})


@router.get("/ready")
async def readiness(request: Request) -> JSONResponse:
    try:
        await asyncio.wait_for(pool_of(request).fetchval("SELECT 1 FROM public.workspaces LIMIT 1"), timeout=5)
    except Exception:  # noqa: BLE001 - any failure means "not ready"
        return JSONResponse({"status": "unavailable", "database": "unreachable"}, status_code=503)
    return JSONResponse({"status": "ready", "database": "ok"})
