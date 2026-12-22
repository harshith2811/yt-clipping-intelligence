"""YT-Clipper cloud control plane (Render Free, <120 MB RAM).

Run with:  uvicorn cloud_api.app.main:create_app --factory --host 0.0.0.0 --port $PORT
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

import asyncpg
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import ApiErrorCode

from .config import Settings
from .db import create_pool
from .deps import Housekeeper
from .errors import ApiError
from .logging_setup import configure_logging
from .middleware import SYNC_BODY_LIMIT, AdmissionMiddleware
from .ratelimit import Limiters
from .routers import clips, devices, health, jobs, join, worker
from .storage import SupabaseStorage

logger = logging.getLogger("ytc.cloud")


def _error_response(request: Request, status: int, code: str, message: str,
                    headers: Optional[dict[str, str]] = None, details: Optional[list] = None) -> JSONResponse:
    body: dict = {"code": code, "message": message, "request_id": getattr(request.state, "request_id", None)}
    if details:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


def create_app(
    settings: Optional[Settings] = None,
    *,
    pool: Optional[asyncpg.Pool] = None,
    storage: Optional[SupabaseStorage] = None,
    limiters: Optional[Limiters] = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        owns_pool = pool is None
        app.state.pool = pool if pool is not None else await create_pool(settings)
        owns_storage = storage is None and settings.storage_configured
        if storage is not None:
            app.state.storage = storage
        elif settings.storage_configured:
            app.state.storage = SupabaseStorage(settings.supabase_url, settings.supabase_service_role_key)  # type: ignore[arg-type]
        else:
            app.state.storage = None
            logger.warning("Supabase Storage not configured: preview grants will fail closed (503)")
        if not settings.realtime_configured:
            logger.warning("SUPABASE_JWT_SECRET / SUPABASE_ANON_KEY not configured: workers will use HTTPS polling only")
        try:
            yield
        finally:
            await app.state.housekeeper.drain()
            if owns_storage and app.state.storage is not None:
                await app.state.storage.aclose()
            if owns_pool:
                await app.state.pool.close()

    expose_docs = not settings.is_production
    app = FastAPI(
        title="YT-Clipper Cloud Control Plane",
        version=health.SERVICE_VERSION,
        lifespan=lifespan,
        docs_url="/api/v1/docs" if expose_docs else None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json" if expose_docs else None,
    )
    app.state.settings = settings
    app.state.limiters = limiters or Limiters.default()
    app.state.housekeeper = Housekeeper(settings.housekeeping_interval_seconds)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return _error_response(request, exc.status_code, exc.code.value, exc.message, exc.headers, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", ""), "type": e.get("type", "")}
                   for e in exc.errors()]
        return _error_response(request, 422, ApiErrorCode.VALIDATION_FAILED.value, "Request failed validation",
                               details=details)

    @app.exception_handler(asyncpg.PostgresError)
    async def _postgres(request: Request, exc: asyncpg.PostgresError) -> JSONResponse:
        if getattr(exc, "sqlstate", None) == "YC429":
            return _error_response(request, 429, ApiErrorCode.QUOTA_EXCEEDED.value, str(exc).split(": ", 1)[-1])
        if getattr(exc, "sqlstate", None) == "YC422":
            return _error_response(request, 422, ApiErrorCode.VALIDATION_FAILED.value, str(exc).split(": ", 1)[-1])
        if getattr(exc, "sqlstate", None) == "YC409":
            return _error_response(request, 409, ApiErrorCode.INVALID_STATE.value, "Conflicting state change")
        logger.error("database error %s (%s): %s", type(exc).__name__, getattr(exc, "sqlstate", "?"), exc)
        return _error_response(request, 500, ApiErrorCode.INTERNAL_ERROR.value, "Internal error")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error")
        return _error_response(request, 500, ApiErrorCode.INTERNAL_ERROR.value, "Internal error")

    app.include_router(health.router)
    app.include_router(devices.router)
    app.include_router(devices.workspaces_router)
    app.include_router(worker.router)
    app.include_router(jobs.router)
    app.include_router(clips.router)
    app.include_router(join.router)

    if settings.cors_allowed_origins:
        # Browser access is limited to the human endpoints; workers never use CORS.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allowed_origins),
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
            allow_credentials=False,
            max_age=600,
        )
    app.add_middleware(AdmissionMiddleware, body_limits={"/api/v1/worker/sync": SYNC_BODY_LIMIT})
    return app
