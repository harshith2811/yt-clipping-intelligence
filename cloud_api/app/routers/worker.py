"""Edge worker endpoints: pairing, sync, and preview grants."""

from __future__ import annotations

import logging

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import (
    ApiErrorCode,
    PreviewCompleteRequest,
    PreviewCompleteResponse,
    PreviewGrantRequest,
    WorkerPairRequest,
    WorkerSyncRequest,
)

from .. import idempotency
from ..auth import DevicePrincipal, authenticate_device
from ..deps import client_ip, enforce, limiters_of, parse_body, pool_of, settings_of
from ..errors import ApiError, rate_limited
from ..realtime import mint_device_realtime_grant
from ..security import request_fingerprint
from ..services import pairing, previews, sync
from ..storage import StorageError

logger = logging.getLogger("ytc.cloud.worker")

router = APIRouter(prefix="/api/v1/worker", tags=["worker"])


async def _device(request: Request) -> DevicePrincipal:
    """Authenticate a device; repeated *failures* from one address are throttled before the DB is hit."""
    limiter = limiters_of(request).failed_auth_ip
    ip = client_ip(request)
    wait = limiter.retry_after(ip)
    if wait > 0:
        raise rate_limited(wait)
    try:
        return await authenticate_device(request, pool_of(request))
    except ApiError as exc:
        if exc.status_code == 401:
            limiter.try_acquire(ip)
        raise


@router.post("/pair")
async def pair(request: Request) -> JSONResponse:
    """Public endpoint gated by a single-use pairing code and Ed25519 proof of possession."""
    limiters = limiters_of(request)
    ip = client_ip(request)
    enforce(limiters.unauthenticated_ip, ip)
    enforce(limiters.pairing_ip, ip)
    req = parse_body(WorkerPairRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        response = await pairing.complete_pairing(conn, settings_of(request), req)
    return JSONResponse(response.model_dump(mode="json"), status_code=201)


@router.post("/sync")
async def worker_sync(request: Request) -> JSONResponse:
    """Atomic heartbeat + fenced event ingestion + lease renewal + next-job dispatch."""
    pool = pool_of(request)
    settings = settings_of(request)
    device = await _device(request)
    enforce(limiters_of(request).device_sync, device.principal_key)
    key = idempotency.require_idempotency_key(request)
    body = await request.body()
    req = parse_body(WorkerSyncRequest, body)
    sync.validate_envelope(device, req)
    fingerprint = request_fingerprint("POST", request.url.path, device.principal_key, body)

    replayed = False
    async with pool.acquire() as conn:
        async with conn.transaction():
            stored = await idempotency.begin(conn, device.principal_key, key, fingerprint)
            if stored is not None:
                payload, status_code, replayed = stored.body, stored.status_code, True
            else:
                payload = await sync.process_sync(conn, settings, device, req)
                status_code = 200
                await idempotency.complete(conn, device.principal_key, key, status_code, payload)

    request.app.state.housekeeper.maybe_run(pool, request.app.state.storage, settings.preview_bucket)
    grant = mint_device_realtime_grant(settings, device.device_id, device.workspace_id)
    payload = {**payload, "realtime": grant.model_dump(mode="json") if grant else None}
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    return JSONResponse(payload, status_code=status_code, headers=headers)


@router.post("/preview-grant")
async def preview_grant(request: Request) -> JSONResponse:
    """Signed, short-lived Supabase Storage upload URL for one 720p proxy or WebP poster."""
    pool = pool_of(request)
    settings = settings_of(request)
    device = await _device(request)
    enforce(limiters_of(request).device_preview, device.principal_key)
    storage = request.app.state.storage
    if storage is None:
        raise ApiError(503, ApiErrorCode.STORAGE_NOT_CONFIGURED,
                       "Remote previews are disabled: Supabase Storage is not configured")
    key = idempotency.require_idempotency_key(request)
    body = await request.body()
    req = parse_body(PreviewGrantRequest, body)
    fingerprint = request_fingerprint("POST", request.url.path, device.principal_key, body)

    async with pool.acquire() as conn:
        async with conn.transaction():
            stored = await idempotency.begin(conn, device.principal_key, key, fingerprint)
            if stored is not None:
                reserved = stored.body
            else:
                reserved = await previews.reserve_preview(conn, device, req)
                await idempotency.complete(conn, device.principal_key, key, 201, reserved)

    try:
        grant = await previews.sign_preview(storage, settings.preview_bucket, reserved)
    except StorageError as exc:
        logger.warning("preview signing failed for %s: %s", reserved["object_path"], exc)
        raise ApiError(503, ApiErrorCode.STORAGE_UNAVAILABLE,
                       "Storage is temporarily unavailable; retry with the same Idempotency-Key") from None
    return JSONResponse(grant.model_dump(mode="json"), status_code=201)


@router.post("/preview-complete")
async def preview_complete(request: Request) -> JSONResponse:
    """Mark a granted preview as successfully uploaded and verify its sha256."""
    limiters = limiters_of(request)
    pool = pool_of(request)
    device = await _device(request)
    enforce(limiters.device_preview, device.principal_key)
    storage = request.app.state.storage
    if storage is None:
        raise ApiError(503, ApiErrorCode.STORAGE_NOT_CONFIGURED,
                       "Remote previews are disabled: Supabase Storage is not configured")
    req = parse_body(PreviewCompleteRequest, await request.body())

    async with pool.acquire() as conn:
        grant = await previews.find_grant(conn, device, req)
    if grant["status"] != "UPLOADED":
        # Outside any transaction: prove the object really exists before recording it.
        try:
            size = await storage.object_size(settings_of(request).preview_bucket, grant["object_path"])
        except StorageError as exc:
            logger.warning("preview verification failed for %s: %s", grant["object_path"], exc)
            raise ApiError(503, ApiErrorCode.STORAGE_UNAVAILABLE, "Storage is temporarily unavailable") from None
        async with pool.acquire() as conn:
            async with conn.transaction():
                await previews.mark_uploaded(conn, device, req, grant, size)
    resp = PreviewCompleteResponse(preview_id=grant["id"], status="UPLOADED")
    return JSONResponse(resp.model_dump(mode="json"), status_code=200)

