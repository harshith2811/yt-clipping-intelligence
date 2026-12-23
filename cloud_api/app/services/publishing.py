"""Publish-intent lifecycle: create, approve, grant at claim time, settle at job end.

The edge may only publish with a :class:`PublishIntentGrant`, and a grant is only
issued inside a freshly fenced claim for an intent that a human approved. Issuing
it moves the intent to PUBLISHING in the same transaction, so a second claim of the
same job can never receive it again; migration 005 then turns any intent left in
PUBLISHING when the lease ends into RECONCILE_REQUIRED.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import asyncpg

from ytc_protocol.worker_protocol import (
    ApiErrorCode,
    ClipApprovalRequest,
    ClipApprovalResponse,
    CreatePublishIntentRequest,
    PublishIntentGrant,
    PublishIntentResponse,
    PublishResult,
    PublishState,
    ResolveIntentRequest,
    publish_metadata,
    publish_metadata_hash,
)

from .. import audit
from ..auth import DevicePrincipal, UserPrincipal
from ..errors import ApiError, forbidden, not_found

_EDITORS = ("owner", "admin", "editor")


async def _require_editor(conn: asyncpg.Connection, workspace_id: UUID, user: UserPrincipal, hidden: str) -> None:
    role = await conn.fetchval(
        "SELECT role FROM public.memberships WHERE workspace_id = $1 AND user_id = $2", workspace_id, user.user_id
    )
    if role is None:
        raise not_found(hidden)  # do not reveal other tenants' resources
    if role not in _EDITORS:
        raise forbidden("Editor, admin or owner role required")


async def create_intent(
    conn: asyncpg.Connection, user: UserPrincipal, clip_id: str, req: CreatePublishIntentRequest
) -> PublishIntentResponse:
    async with conn.transaction():
        await _require_editor(conn, req.workspace_id, user, "Workspace not found")
        job_id = await conn.fetchval(
            """
            SELECT id FROM public.jobs
            WHERE workspace_id = $1 AND state = 'SUCCEEDED'
              AND result -> 'artifacts' @> jsonb_build_array(jsonb_build_object('clip_id', $2::text))
            ORDER BY finished_at DESC LIMIT 1
            """,
            req.workspace_id, clip_id,
        )
        if job_id is None:
            raise not_found(f"Clip '{clip_id}' has not been rendered in this workspace")
        metadata = publish_metadata(req.metadata)
        try:
            intent_id = await conn.fetchval(
                """
                INSERT INTO public.publish_intents
                    (workspace_id, job_id, clip_id, platform, destination_ref, idempotency_key, metadata)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING id
                """,
                req.workspace_id, job_id, clip_id, req.platform.value, req.destination_ref,
                f"intent_{secrets.token_hex(16)}", metadata,
            )
        except asyncpg.UniqueViolationError:
            raise ApiError(409, ApiErrorCode.INVALID_STATE,
                           "A live publish intent already exists for this clip and destination") from None
        await audit.append(
            conn, workspace_id=req.workspace_id, actor_type="user", actor_id=str(user.user_id),
            event_type="PUBLISH_INTENT_CREATED",
            payload={"intent_id": str(intent_id), "clip_id": clip_id, "platform": req.platform.value},
        )
    return PublishIntentResponse(
        intent_id=intent_id, workspace_id=req.workspace_id, clip_id=clip_id, platform=req.platform,
        destination_ref=req.destination_ref, state=PublishState.REVIEW_REQUIRED,
        metadata_hash=publish_metadata_hash(req.platform.value, req.destination_ref, metadata),
    )


async def approve_intent(
    conn: asyncpg.Connection, user: UserPrincipal, clip_id: str, req: ClipApprovalRequest
) -> ClipApprovalResponse:
    missing = f"Publish intent not found for clip '{clip_id}'"
    async with conn.transaction():
        intent = await conn.fetchrow(
            """
            SELECT id, workspace_id, clip_id, platform, destination_ref, state, metadata
            FROM public.publish_intents WHERE id = $1 AND clip_id = $2 FOR UPDATE
            """,
            req.intent_id, clip_id,
        )
        if intent is None:
            raise not_found(missing)
        await _require_editor(conn, intent["workspace_id"], user, missing)
        if intent["state"] != "REVIEW_REQUIRED":
            raise ApiError(409, ApiErrorCode.INVALID_STATE, f"Cannot approve an intent in '{intent['state']}' state")

        rendered = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM public.jobs
                WHERE workspace_id = $1 AND state = 'SUCCEEDED'
                  AND result -> 'artifacts' @> jsonb_build_array(
                        jsonb_build_object('clip_id', $2::text, 'sha256', $3::text)))
            """,
            intent["workspace_id"], clip_id, req.artifact_sha256,
        )
        if not rendered:
            raise ApiError(422, ApiErrorCode.VALIDATION_FAILED,
                           "artifact_sha256 does not match any rendered artifact of this clip")
        expected = publish_metadata_hash(intent["platform"], intent["destination_ref"], intent["metadata"])
        if req.metadata_hash != expected:
            raise ApiError(422, ApiErrorCode.VALIDATION_FAILED,
                           "metadata_hash does not match the intent's stored metadata")

        now = datetime.now(timezone.utc)
        await conn.execute(
            """
            UPDATE public.publish_intents
            SET state = 'APPROVED', artifact_sha256 = $2, metadata_hash = $3, approved_by = $4, approved_at = $5
            WHERE id = $1
            """,
            intent["id"], req.artifact_sha256, req.metadata_hash, user.user_id, now,
        )
        await audit.append(
            conn, workspace_id=intent["workspace_id"], actor_type="user", actor_id=str(user.user_id),
            event_type="CLIP_APPROVED",
            payload={"intent_id": str(intent["id"]), "clip_id": clip_id, "platform": intent["platform"],
                     "artifact_sha256": req.artifact_sha256, "metadata_hash": req.metadata_hash},
        )
    return ClipApprovalResponse(intent_id=intent["id"], clip_id=clip_id, approved=True,
                                approved_by=user.user_id, approved_at=now)


async def resolve_intent(
    conn: asyncpg.Connection, user: UserPrincipal, clip_id: str, req: ResolveIntentRequest
) -> PublishState:
    """Human decision for RECONCILE_REQUIRED: the post is live, or it definitely is not."""
    missing = f"Publish intent not found for clip '{clip_id}'"
    async with conn.transaction():
        intent = await conn.fetchrow(
            "SELECT id, workspace_id, state FROM public.publish_intents WHERE id = $1 AND clip_id = $2 FOR UPDATE",
            req.intent_id, clip_id,
        )
        if intent is None:
            raise not_found(missing)
        await _require_editor(conn, intent["workspace_id"], user, missing)
        if intent["state"] != "RECONCILE_REQUIRED":
            raise ApiError(409, ApiErrorCode.INVALID_STATE, f"Intent is '{intent['state']}', not RECONCILE_REQUIRED")
        await conn.execute(
            "UPDATE public.publish_intents SET state = $2, provider_video_id = coalesce($3, provider_video_id) WHERE id = $1",
            intent["id"], req.outcome.value, req.provider_video_id,
        )
        await audit.append(
            conn, workspace_id=intent["workspace_id"], actor_type="user", actor_id=str(user.user_id),
            event_type="PUBLISH_RESOLVED_BY_USER",
            payload={"intent_id": str(intent["id"]), "outcome": req.outcome.value,
                     "provider_video_id": req.provider_video_id},
        )
    return req.outcome


def _intent_ids(payload: dict[str, Any], prefix: str) -> list[UUID]:
    ids: list[UUID] = []
    steps = payload.get("steps") if isinstance(payload, dict) else None
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict) or not str(step.get("capability", "")).startswith(prefix):
            continue
        inputs = step.get("inputs")
        raw = inputs.get("intent_id") if isinstance(inputs, dict) else None
        try:
            ids.append(UUID(str(raw)))
        except ValueError:
            continue
    return ids


async def grant_for_claim(
    conn: asyncpg.Connection, device: DevicePrincipal, job_id: UUID, payload: dict[str, Any]
) -> list[PublishIntentGrant]:
    rows = list(await conn.fetch(
        """
        UPDATE public.publish_intents
        SET state = 'PUBLISHING', active_job_id = $3
        WHERE id = ANY($1::uuid[]) AND workspace_id = $2 AND state = 'APPROVED'
        RETURNING *
        """,
        _intent_ids(payload, "publish."), device.workspace_id, job_id,
    ))
    granted_state = {row["id"]: PublishState.APPROVED for row in rows}
    reconcile = await conn.fetch(
        """
        UPDATE public.publish_intents SET active_job_id = $3
        WHERE id = ANY($1::uuid[]) AND workspace_id = $2 AND state = 'RECONCILE_REQUIRED'
        RETURNING *
        """,
        _intent_ids(payload, "reconcile."), device.workspace_id, job_id,
    )
    granted_state.update({row["id"]: PublishState.RECONCILE_REQUIRED for row in reconcile})
    return [
        PublishIntentGrant(
            intent_id=r["id"], clip_id=r["clip_id"], platform=r["platform"], destination_ref=r["destination_ref"],
            state=granted_state[r["id"]], artifact_sha256=r["artifact_sha256"], metadata_hash=r["metadata_hash"],
            approved_by=r["approved_by"], approved_at=r["approved_at"],
        )
        for r in [*rows, *reconcile]
        if r["approved_by"] is not None
    ]


async def settle(
    conn: asyncpg.Connection, device: DevicePrincipal, job_id: UUID, results: list[PublishResult]
) -> None:
    """Apply definite outcomes. Must run before the job's lease is released."""
    for result in results:
        state = await conn.fetchval(
            """
            UPDATE public.publish_intents
            SET state = $4, provider_video_id = coalesce($5, provider_video_id),
                last_error = CASE WHEN $6::text IS NULL THEN last_error
                                  ELSE jsonb_build_object('message', $6::text, 'job_id', $2::uuid) END
            WHERE id = $1 AND active_job_id = $2 AND workspace_id = $3
              AND state IN ('PUBLISHING', 'RECONCILE_REQUIRED') AND state <> $4
            RETURNING state
            """,
            result.intent_id, job_id, device.workspace_id, result.state.value, result.provider_video_id, result.detail,
        )
        if state is not None:
            await audit.append(
                conn, workspace_id=device.workspace_id, actor_type="device", actor_id=str(device.device_id),
                event_type=f"PUBLISH_{state}",
                payload={"intent_id": str(result.intent_id), "job_id": str(job_id),
                         "provider_video_id": result.provider_video_id},
            )
