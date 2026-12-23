"""Clips API: publish intents, review and approval."""

from __future__ import annotations

import logging
import re
import uuid

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import (
    CLIP_ID_PATTERN,
    ApiErrorCode,
    CancelIntentRequest,
    ClipApprovalRequest,
    CreatePublishIntentRequest,
    ResolveIntentRequest,
)

from ..auth import authenticate_user
from ..deps import enforce, limiters_of, parse_body, pool_of, settings_of
from ..errors import ApiError, not_found
from ..services import publishing
from ..storage import StorageError

logger = logging.getLogger("ytc.cloud")
router = APIRouter(prefix="/api/v1/clips", tags=["clips"])
PREVIEW_URL_TTL_S = 600
_CLIP_RE = re.compile(CLIP_ID_PATTERN)


def _clip(clip_id: str) -> str:
    if not _CLIP_RE.match(clip_id):
        raise not_found("Clip not found")
    return clip_id


def _uuid_param(raw: str | None, name: str) -> uuid.UUID | None:
    if raw is None or raw == "":
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, f"{name} must be a UUID") from None


@router.get("")
async def list_clips(request: Request) -> JSONResponse:
    """Rendered clips of a workspace (``?workspace_id=``, ``limit`` 1-200), each with its live intents."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    workspace_id = _uuid_param(request.query_params.get("workspace_id"), "workspace_id")
    if workspace_id is None:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, "workspace_id is required")
    try:
        limit = max(1, min(int(request.query_params.get("limit", "100")), 200))
    except ValueError:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, "limit must be an integer") from None
    async with pool_of(request).acquire() as conn:
        items = await publishing.list_rendered_clips(conn, user, workspace_id, limit)
    return JSONResponse(items)


@router.get("/intents")
async def list_intents(request: Request) -> JSONResponse:
    """Publish intents in the caller's workspaces; those needing a human come first.

    Query: ``workspace_id`` (optional), ``state`` (repeatable), ``limit`` (1-200, default 100).
    """
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    workspace_id = _uuid_param(request.query_params.get("workspace_id"), "workspace_id")
    states = request.query_params.getlist("state")
    unknown = sorted(set(states) - set(publishing._REVIEW_STATES))
    if unknown:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, f"Unknown state: {', '.join(unknown)}")
    try:
        limit = int(request.query_params.get("limit", "100"))
    except ValueError:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, "limit must be an integer") from None
    limit = max(1, min(limit, 200))
    async with pool_of(request).acquire() as conn:
        items = await publishing.list_intents(conn, user, workspace_id, states, limit)
    return JSONResponse(items)


@router.get("/{clip_id}/preview")
async def clip_preview(clip_id: str, request: Request) -> JSONResponse:
    """Short-lived signed URLs for the newest uploaded preview video and poster of a clip."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    workspace_id = _uuid_param(request.query_params.get("workspace_id"), "workspace_id")
    if workspace_id is None:
        raise ApiError(422, ApiErrorCode.VALIDATION_FAILED, "workspace_id is required")
    async with pool_of(request).acquire() as conn:
        found = await publishing.latest_previews(conn, user, workspace_id, _clip(clip_id))
    if "video" not in found:
        raise not_found("No live preview for this clip; previews are kept for 24 hours")
    storage = request.app.state.storage
    if storage is None:
        raise ApiError(503, ApiErrorCode.STORAGE_NOT_CONFIGURED,
                       "Remote previews are disabled: Supabase Storage is not configured")
    bucket = settings_of(request).preview_bucket
    body: dict = {"expires_in": PREVIEW_URL_TTL_S}
    try:
        for kind, row in found.items():
            body[kind] = {
                "url": await storage.create_signed_download_url(bucket, row["object_path"], PREVIEW_URL_TTL_S),
                "width": row["width"],
                "height": row["height"],
                "duration_s": float(row["duration_s"]) if row["duration_s"] is not None else None,
                "sha256": row["sha256"],
            }
    except StorageError as exc:
        logger.warning("preview read signing failed for clip %s: %s", clip_id, exc)
        raise ApiError(503, ApiErrorCode.STORAGE_UNAVAILABLE, "Storage is temporarily unavailable") from None
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.post("/{clip_id}/intents")
async def create_intent(clip_id: str, request: Request) -> JSONResponse:
    """Create a REVIEW_REQUIRED publish intent for a rendered clip and one destination."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(CreatePublishIntentRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        resp = await publishing.create_intent(conn, user, _clip(clip_id), req)
    return JSONResponse(resp.model_dump(mode="json"), status_code=201)


@router.post("/{clip_id}/approve")
async def approve_clip(clip_id: str, request: Request) -> JSONResponse:
    """Approve one intent (editor+), binding the rendered artifact hash and metadata hash."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(ClipApprovalRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        resp = await publishing.approve_intent(conn, user, _clip(clip_id), req)
    return JSONResponse(resp.model_dump(mode="json"))


@router.post("/{clip_id}/resolve")
async def resolve_clip(clip_id: str, request: Request) -> JSONResponse:
    """Record a human decision for an intent stuck in RECONCILE_REQUIRED (editor+)."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(ResolveIntentRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        state = await publishing.resolve_intent(conn, user, _clip(clip_id), req)
    return JSONResponse({"intent_id": str(req.intent_id), "state": state.value})


@router.post("/{clip_id}/cancel")
async def cancel_clip_intent(clip_id: str, request: Request) -> JSONResponse:
    """Reject an intent before publishing starts (editor+)."""
    user = await authenticate_user(request, settings_of(request))
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(CancelIntentRequest, await request.body())
    async with pool_of(request).acquire() as conn:
        state = await publishing.cancel_intent(conn, user, _clip(clip_id), req.intent_id)
    return JSONResponse({"intent_id": str(req.intent_id), "state": state.value})
