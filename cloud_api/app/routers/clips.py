"""Clips API: publish intents, review and approval."""

from __future__ import annotations

import re

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import CLIP_ID_PATTERN, ClipApprovalRequest, CreatePublishIntentRequest, ResolveIntentRequest

from ..auth import authenticate_user
from ..deps import enforce, limiters_of, parse_body, pool_of, settings_of
from ..errors import not_found
from ..services import publishing

router = APIRouter(prefix="/api/v1/clips", tags=["clips"])
_CLIP_RE = re.compile(CLIP_ID_PATTERN)


def _clip(clip_id: str) -> str:
    if not _CLIP_RE.match(clip_id):
        raise not_found("Clip not found")
    return clip_id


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
