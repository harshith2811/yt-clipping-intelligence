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


# --------------------------------------------------------------------------- review queue

_REVIEW_STATES = ("REVIEW_REQUIRED", "APPROVED", "PUBLISHING", "PUBLISHED", "RECONCILE_REQUIRED", "FAILED", "CANCELED")


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


async def list_intents(
    conn: asyncpg.Connection, user: UserPrincipal, workspace_id: UUID | None, states: list[str], limit: int
) -> list[dict[str, Any]]:
    """Intents in the caller's workspaces, newest first, with what a reviewer must see to approve.

    ``metadata_hash`` is recomputed from the stored metadata, and ``artifacts`` are the rendered
    files of the bound job, so approving echoes back exactly what was shown.
    """
    rows = await conn.fetch(
        """
        SELECT i.id, i.workspace_id, i.job_id, i.clip_id, i.platform, i.destination_ref, i.state, i.metadata,
               i.artifact_sha256, i.approved_by, i.approved_at, i.provider_video_id, i.last_error,
               i.created_at, i.updated_at, m.role,
               coalesce((
                   SELECT jsonb_agg(a) FROM jsonb_array_elements(j.result -> 'artifacts') a
                   WHERE a ->> 'clip_id' = i.clip_id
               ), '[]'::jsonb) AS artifacts,
               EXISTS (
                   SELECT 1 FROM public.previews p
                   WHERE p.workspace_id = i.workspace_id AND p.clip_id = i.clip_id AND p.kind = 'video'
                     AND p.status = 'UPLOADED' AND p.retention_expires_at > now()
               ) AS has_preview
        FROM public.publish_intents i
        JOIN public.memberships m ON m.workspace_id = i.workspace_id AND m.user_id = $1
        LEFT JOIN public.jobs j ON j.id = i.job_id
        WHERE ($2::uuid IS NULL OR i.workspace_id = $2)
          AND (cardinality($3::text[]) = 0 OR i.state = ANY($3::text[]))
        ORDER BY (i.state IN ('REVIEW_REQUIRED', 'RECONCILE_REQUIRED')) DESC, i.created_at DESC
        LIMIT $4
        """,
        user.user_id, workspace_id, states, limit,
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        metadata = dict(r["metadata"] or {})
        artifacts = [
            {k: a.get(k) for k in ("sha256", "duration_s", "width", "height", "byte_size")}
            for a in (r["artifacts"] or []) if isinstance(a, dict)
        ]
        out.append({
            "intent_id": str(r["id"]),
            "workspace_id": str(r["workspace_id"]),
            "job_id": str(r["job_id"]) if r["job_id"] else None,
            "clip_id": r["clip_id"],
            "platform": r["platform"],
            "destination_ref": r["destination_ref"],
            "state": r["state"],
            "metadata": metadata,
            "metadata_hash": publish_metadata_hash(r["platform"], r["destination_ref"], metadata),
            "artifacts": artifacts,
            "approved_sha256": r["artifact_sha256"],
            "approved_by": str(r["approved_by"]) if r["approved_by"] else None,
            "approved_at": _iso(r["approved_at"]),
            "provider_video_id": r["provider_video_id"],
            "last_error": r["last_error"],
            "has_preview": r["has_preview"],
            "can_edit": r["role"] in _EDITORS,
            "created_at": _iso(r["created_at"]),
            "updated_at": _iso(r["updated_at"]),
        })
    return out


async def cancel_intent(conn: asyncpg.Connection, user: UserPrincipal, clip_id: str, intent_id: UUID) -> PublishState:
    """Reject an intent before publishing starts (REVIEW_REQUIRED or APPROVED -> CANCELED)."""
    missing = f"Publish intent not found for clip '{clip_id}'"
    async with conn.transaction():
        intent = await conn.fetchrow(
            "SELECT id, workspace_id, state FROM public.publish_intents WHERE id = $1 AND clip_id = $2 FOR UPDATE",
            intent_id, clip_id,
        )
        if intent is None:
            raise not_found(missing)
        await _require_editor(conn, intent["workspace_id"], user, missing)
        if intent["state"] not in ("REVIEW_REQUIRED", "APPROVED"):
            raise ApiError(409, ApiErrorCode.INVALID_STATE,
                           f"Cannot cancel an intent in '{intent['state']}' state; publishing has already started")
        await conn.execute("UPDATE public.publish_intents SET state = 'CANCELED' WHERE id = $1", intent["id"])
        await audit.append(
            conn, workspace_id=intent["workspace_id"], actor_type="user", actor_id=str(user.user_id),
            event_type="PUBLISH_INTENT_CANCELED",
            payload={"intent_id": str(intent["id"]), "clip_id": clip_id, "previous_state": intent["state"]},
        )
    return PublishState.CANCELED


async def latest_previews(conn: asyncpg.Connection, user: UserPrincipal, workspace_id: UUID, clip_id: str
                          ) -> dict[str, dict[str, Any]]:
    """Newest live uploaded preview of each kind for a clip the caller's workspace owns."""
    member = await conn.fetchval(
        "SELECT 1 FROM public.memberships WHERE workspace_id = $1 AND user_id = $2", workspace_id, user.user_id)
    if not member:
        raise not_found("Preview not found")
    rows = await conn.fetch(
        """
        SELECT DISTINCT ON (kind) kind, object_path, width, height, duration_s, sha256, retention_expires_at
        FROM public.previews
        WHERE workspace_id = $1 AND clip_id = $2 AND status = 'UPLOADED' AND retention_expires_at > now()
        ORDER BY kind, created_at DESC
        """,
        workspace_id, clip_id,
    )
    return {r["kind"]: dict(r) for r in rows}


async def list_rendered_clips(conn: asyncpg.Connection, user: UserPrincipal, workspace_id: UUID, limit: int
                              ) -> list[dict[str, Any]]:
    """Rendered artifacts from finished jobs in a workspace, newest first, with their live intents."""
    member = await conn.fetchval(
        "SELECT role FROM public.memberships WHERE workspace_id = $1 AND user_id = $2", workspace_id, user.user_id)
    if not member:
        raise not_found("Workspace not found")
    rows = await conn.fetch(
        """
        SELECT j.id AS job_id, j.finished_at, a AS artifact
        FROM public.jobs j, jsonb_array_elements(
            CASE WHEN jsonb_typeof(j.result -> 'artifacts') = 'array' THEN j.result -> 'artifacts' ELSE '[]'::jsonb END) a
        WHERE j.workspace_id = $1 AND j.state = 'SUCCEEDED'
        ORDER BY j.finished_at DESC NULLS LAST, j.created_at DESC
        LIMIT $2
        """,
        workspace_id, limit,
    )
    clip_ids = sorted({r["artifact"].get("clip_id") for r in rows if isinstance(r["artifact"], dict)} - {None})
    intents = await conn.fetch(
        """
        SELECT clip_id, platform, destination_ref, state FROM public.publish_intents
        WHERE workspace_id = $1 AND clip_id = ANY($2::text[]) AND state NOT IN ('FAILED', 'CANCELED')
        """,
        workspace_id, clip_ids,
    )
    previews = {r["clip_id"] for r in await conn.fetch(
        """
        SELECT DISTINCT clip_id FROM public.previews
        WHERE workspace_id = $1 AND clip_id = ANY($2::text[]) AND kind = 'video'
          AND status = 'UPLOADED' AND retention_expires_at > now()
        """,
        workspace_id, clip_ids,
    )}
    out: list[dict[str, Any]] = []
    for r in rows:
        a = r["artifact"]
        if not isinstance(a, dict) or not a.get("clip_id"):
            continue
        out.append({
            "clip_id": a["clip_id"],
            "job_id": str(r["job_id"]),
            "finished_at": _iso(r["finished_at"]),
            "sha256": a.get("sha256"),
            "duration_s": a.get("duration_s"),
            "width": a.get("width"),
            "height": a.get("height"),
            "byte_size": a.get("byte_size"),
            "has_preview": a["clip_id"] in previews,
            "live_intents": [
                {"platform": i["platform"], "destination_ref": i["destination_ref"], "state": i["state"]}
                for i in intents if i["clip_id"] == a["clip_id"]
            ],
        })
    return out
