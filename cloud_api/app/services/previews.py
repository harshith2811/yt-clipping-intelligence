"""Preview upload grants for 720p micro-proxies (06_BANDWIDTH_AND_PREVIEW_POLICY.md).

Guards, in order:
  * the caller must hold the job's *current* lease (fence match) -> else 409 STALE_LEASE
  * the declared object must be a 720p-or-smaller proxy within size caps (contract + DB CHECKs)
  * workspace daily preview quota and 3-previews-per-clip cap (durable, row-counted)
The signed URL is minted after commit and never persisted, so replays re-sign.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4

import asyncpg

from ytc_protocol.worker_protocol import (
    ApiErrorCode,
    PreviewCompleteRequest,
    PreviewGrantRequest,
    PreviewGrantResponse,
    PreviewKind,
)

from ..auth import DevicePrincipal
from ..errors import ApiError, quota_exceeded, stale_lease
from ..storage import SupabaseStorage

MAX_PREVIEWS_PER_CLIP = 3
_EXTENSIONS = {PreviewKind.VIDEO: "mp4", PreviewKind.POSTER: "webp"}


async def reserve_preview(
    conn: asyncpg.Connection, device: DevicePrincipal, req: PreviewGrantRequest
) -> dict[str, Any]:
    """Validate the lease and quotas, insert the preview row, and return the replayable body."""
    job = await conn.fetchrow(
        """
        SELECT fence_seq, lease_device_id, state
        FROM public.jobs
        WHERE id = $1 AND workspace_id = $2
        FOR SHARE
        """,
        req.job_id, device.workspace_id,
    )
    if (
        job is None
        or job["lease_device_id"] != device.device_id
        or job["fence_seq"] != req.fence
        or job["state"] not in ("LEASED", "RUNNING")
    ):
        raise stale_lease("Preview grants require the current lease on this job")

    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('ytc:previews:' || $1::uuid::text, 0))", device.workspace_id
    )
    used_today, daily_limit, per_clip = await conn.fetchrow(
        """
        SELECT
            (SELECT count(*) FROM public.previews
              WHERE workspace_id = $1
                AND created_at >= (date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')),
            (SELECT daily_preview_limit FROM public.workspaces WHERE id = $1),
            (SELECT count(*) FROM public.previews WHERE job_id = $2 AND clip_id = $3 AND kind = $4)
        """,
        device.workspace_id, req.job_id, req.clip_id, req.kind.value,
    )
    if used_today >= daily_limit:
        raise quota_exceeded(f"Daily remote preview limit ({daily_limit}) reached for this workspace")
    if per_clip >= MAX_PREVIEWS_PER_CLIP:
        raise quota_exceeded(f"Clip {req.clip_id} already has {per_clip} {req.kind.value} previews")

    preview_id = uuid4()
    object_path = f"{device.workspace_id}/{req.job_id}/{req.clip_id}/{preview_id}.{_EXTENSIONS[req.kind]}"
    retention = await conn.fetchval(
        """
        INSERT INTO public.previews
            (id, workspace_id, job_id, device_id, clip_id, kind, object_path, content_type,
             byte_size, width, height, duration_s, sha256)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        RETURNING retention_expires_at
        """,
        preview_id, device.workspace_id, req.job_id, device.device_id, req.clip_id, req.kind.value, object_path,
        req.content_type, req.byte_size, req.width, req.height, req.duration_s, req.sha256,
    )
    return {
        "preview_id": str(preview_id),
        "object_path": object_path,
        "content_type": req.content_type,
        "retention_expires_at": retention.isoformat(),
    }


async def sign_preview(storage: SupabaseStorage, bucket: str, reserved: dict[str, Any]) -> PreviewGrantResponse:
    upload_url = await storage.create_signed_upload_url(bucket, reserved["object_path"])
    return PreviewGrantResponse(
        preview_id=UUID(reserved["preview_id"]),
        object_path=reserved["object_path"],
        upload_url=upload_url,
        upload_headers={"Content-Type": reserved["content_type"], "x-upsert": "false"},
        retention_expires_at=reserved["retention_expires_at"],
    )


async def _require_lease(conn: asyncpg.Connection, device: DevicePrincipal, req: PreviewCompleteRequest) -> None:
    job = await conn.fetchrow(
        "SELECT fence_seq, lease_device_id, state FROM public.jobs WHERE id = $1 AND workspace_id = $2 FOR SHARE",
        req.job_id, device.workspace_id,
    )
    if (
        job is None
        or job["lease_device_id"] != device.device_id
        or job["fence_seq"] != req.fence
        or job["state"] not in ("LEASED", "RUNNING")
    ):
        raise stale_lease("Preview completion requires the current lease on this job")


async def find_grant(conn: asyncpg.Connection, device: DevicePrincipal, req: PreviewCompleteRequest) -> asyncpg.Record:
    """Locate the one grant this completion refers to: by id when given, else by the granted hash."""
    await _require_lease(conn, device, req)
    grant = await conn.fetchrow(
        """
        SELECT id, sha256, byte_size, retention_expires_at, object_path, status
        FROM public.previews
        WHERE job_id = $1 AND clip_id = $2 AND kind = $3 AND workspace_id = $4 AND device_id = $5
          AND status IN ('GRANTED', 'UPLOADED')
          AND CASE WHEN $6::uuid IS NULL THEN sha256 = $7 ELSE id = $6 END
        ORDER BY (status = 'GRANTED') DESC, created_at DESC
        LIMIT 1
        """,
        req.job_id, req.clip_id, req.kind.value, device.workspace_id, device.device_id, req.preview_id, req.sha256,
    )
    if grant is None:
        raise ApiError(404, ApiErrorCode.NOT_FOUND, f"No preview grant matches clip {req.clip_id} ({req.kind.value})")
    if grant["sha256"] != req.sha256 or grant["byte_size"] != req.byte_size:
        raise ApiError(400, ApiErrorCode.VALIDATION_FAILED,
                       "Uploaded preview hash or size does not match granted preview hash and size")
    if grant["status"] == "GRANTED" and grant["retention_expires_at"] <= datetime.now(timezone.utc):
        raise ApiError(410, ApiErrorCode.INVALID_STATE, "Preview upload grant has expired")
    return grant


async def mark_uploaded(
    conn: asyncpg.Connection, device: DevicePrincipal, req: PreviewCompleteRequest, grant: asyncpg.Record,
    stored_size: Optional[int],
) -> None:
    if stored_size is None:
        raise ApiError(409, ApiErrorCode.INVALID_STATE, "The preview object was not found in storage")
    if stored_size != grant["byte_size"]:
        raise ApiError(400, ApiErrorCode.VALIDATION_FAILED, "The stored preview object has a different size")
    await _require_lease(conn, device, req)
    await conn.execute(
        "UPDATE public.previews SET status = 'UPLOADED' WHERE id = $1 AND status = 'GRANTED'", grant["id"]
    )


async def prune_expired(pool: asyncpg.Pool, storage: SupabaseStorage, bucket: str, batch: int = 100) -> int:
    """Delete expired objects from storage, then (only then) mark their rows DELETED."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, object_path FROM public.previews
                WHERE status = 'EXPIRED' ORDER BY retention_expires_at LIMIT $1 FOR UPDATE SKIP LOCKED
                """,
                batch,
            )
            if not rows:
                return 0
            await storage.delete_objects(bucket, [r["object_path"] for r in rows])
            await conn.execute(
                "UPDATE public.previews SET status = 'DELETED' WHERE id = ANY($1::uuid[])", [r["id"] for r in rows]
            )
    return len(rows)
