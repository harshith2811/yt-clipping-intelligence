"""Jobs API: creation and management of compute tasks."""

from __future__ import annotations

import uuid
from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import JSONResponse

from ytc_protocol.worker_protocol import ApiErrorCode, CreateJobRequest, CreateJobResponse

from ..auth import authenticate_user
from ..deps import enforce, limiters_of, parse_body, pool_of, settings_of
from ..errors import ApiError, forbidden, not_found

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


@router.post("")
async def create_job(request: Request) -> JSONResponse:
    """Create a new job in the workspace queue (editor+ role required)."""
    settings = settings_of(request)
    user = await authenticate_user(request, settings)
    enforce(limiters_of(request).user, user.principal_key)
    req = parse_body(CreateJobRequest, await request.body())

    pool = pool_of(request)
    async with pool.acquire() as conn:
        async with conn.transaction():
            target_ws_id = req.workspace_id
            if target_ws_id is None:
                candidates = await conn.fetch(
                    """
                    SELECT workspace_id FROM public.memberships
                    WHERE user_id = $1 AND role IN ('owner', 'admin', 'editor') LIMIT 2
                    """,
                    user.user_id,
                )
                if not candidates:
                    raise forbidden("Editor, admin or owner role required to enqueue jobs")
                if len(candidates) > 1:
                    raise ApiError(400, ApiErrorCode.VALIDATION_FAILED,
                                   "workspace_id is required: you belong to several workspaces")
                target_ws_id = candidates[0]["workspace_id"]
            else:
                role = await conn.fetchval(
                    "SELECT role FROM public.memberships WHERE workspace_id = $1 AND user_id = $2",
                    target_ws_id, user.user_id,
                )
                if role not in ("owner", "admin", "editor"):
                    raise forbidden("Editor, admin or owner role required to enqueue jobs")

            # Step capabilities are merged in by the jobs_payload_guard trigger, for every insert path.
            row = await conn.fetchrow(
                """
                INSERT INTO public.jobs
                    (workspace_id, job_type, priority, payload, required_capabilities, created_by)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING id, state, created_at
                """,
                target_ws_id,
                req.job_type.value,
                req.priority,
                req.payload,
                sorted(set(req.required_capabilities)),
                user.user_id,
            )
            resp = CreateJobResponse(
                job_id=row["id"],
                state=row["state"],
                created_at=row["created_at"],
            )
    return JSONResponse(resp.model_dump(mode="json"), status_code=201)


@router.get("")
async def list_jobs(request: Request) -> JSONResponse:
    """List queue jobs for the user's workspaces."""
    settings = settings_of(request)
    user = await authenticate_user(request, settings)
    enforce(limiters_of(request).user, user.principal_key)
    async with pool_of(request).acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT j.id, j.workspace_id, j.job_type, j.state, j.stage, j.priority,
                   j.progress_percent, j.fence_seq, j.required_capabilities,
                   j.created_at, j.started_at, j.finished_at
            FROM public.jobs j
            JOIN public.memberships m ON m.workspace_id = j.workspace_id
            WHERE m.user_id = $1
            ORDER BY j.created_at DESC
            LIMIT 100
            """,
            user.user_id,
        )
    jobs_data = [
        {
            "id": str(r["id"]),
            "workspace_id": str(r["workspace_id"]),
            "type": r["job_type"],
            "state": r["state"],
            "stageMessage": r["stage"],
            "priority": r["priority"],
            "progressPercent": r["progress_percent"],
            "fenceSeq": r["fence_seq"],
            "requiredCapabilities": list(r["required_capabilities"] or []),
            "createdAt": r["created_at"].isoformat() if r["created_at"] else None,
            "startedAt": r["started_at"].isoformat() if r["started_at"] else None,
            "finishedAt": r["finished_at"].isoformat() if r["finished_at"] else None,
        }
        for r in rows
    ]
    return JSONResponse(jobs_data)


@router.post("/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request) -> JSONResponse:
    """Request job cancellation (editor+ role required)."""
    try:
        job_uuid = uuid.UUID(job_id)
    except ValueError:
        raise ApiError(400, ApiErrorCode.VALIDATION_FAILED, "Invalid job UUID")

    settings = settings_of(request)
    user = await authenticate_user(request, settings)
    enforce(limiters_of(request).user, user.principal_key)
    async with pool_of(request).acquire() as conn:
        role = await conn.fetchval(
            """
            SELECT m.role
            FROM public.jobs j
            JOIN public.memberships m ON m.workspace_id = j.workspace_id
            WHERE j.id = $1 AND m.user_id = $2
            """,
            job_uuid, user.user_id,
        )
        if not role:
            raise not_found("Job not found")
        if role not in ("owner", "admin", "editor"):
            raise forbidden("Editor, admin or owner role required to cancel jobs")

        state = await conn.fetchval(
            """
            UPDATE public.jobs SET cancel_requested = true
            WHERE id = $1 AND state NOT IN ('SUCCEEDED', 'FAILED', 'CANCELED')
            RETURNING state
            """,
            job_uuid,
        )
        if state is None:
            raise ApiError(409, ApiErrorCode.INVALID_STATE, "Job has already finished")
    # Queued jobs cancel immediately (trigger); leased ones stop when the edge acknowledges.
    return JSONResponse({"status": "canceled" if state == "CANCELED" else "cancel_requested",
                         "state": state, "job_id": job_id})
