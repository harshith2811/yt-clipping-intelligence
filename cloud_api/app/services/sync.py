"""Durable-path sync: heartbeat, fenced event ingestion, lease renewal, and atomic claims.

All of it runs inside one transaction per request so a sync is atomic and, with
the Idempotency-Key replay shield, exactly-once from the worker's point of view.

Fencing (Invariant 2): every event and lease renewal names the ``fence`` it was
issued under. The job row is locked and compared against ``jobs.fence_seq``;
a mismatch is rejected with ``STALE_LEASE`` and never mutates state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

import asyncpg

from ytc_protocol.worker_protocol import (
    PROTOCOL_VERSION,
    ApiErrorCode,
    BlockedReason,
    ClaimedJob,
    CommandType,
    EventRejection,
    JobState,
    LeaseGrant,
    RejectionCode,
    WorkerCommand,
    WorkerCompletePayload,
    WorkerEventType,
    WorkerProgress,
    WorkerStage,
    WorkerSyncRequest,
    WorkerSyncResponse,
)

from ..auth import DevicePrincipal
from ..config import Settings
from ..errors import ApiError, forbidden
from . import publishing

POLICY_VERSION = 1
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 900
BLOCKED_RETRY_SECONDS = 300

_ACTIVE = (JobState.LEASED.value, JobState.RUNNING.value)
_TERMINAL_EVENTS = frozenset(
    {WorkerEventType.JOB_SUCCEEDED, WorkerEventType.JOB_FAILED, WorkerEventType.JOB_BLOCKED, WorkerEventType.JOB_CANCELED}
)

CLAIM_SQL = """
WITH next_job AS (
    SELECT j.id
    FROM public.jobs j
    JOIN public.devices d ON d.id = $1
    WHERE j.workspace_id = $2
      AND (j.device_id IS NULL OR j.device_id = $1)
      AND j.state IN ('QUEUED', 'RETRY_WAIT', 'BLOCKED_RESOURCE', 'BLOCKED_NETWORK')
      AND j.cancel_requested = false
      AND j.available_at <= now()
      AND j.job_type = ANY($3::text[])
      AND j.required_capabilities <@ d.capabilities
    ORDER BY j.priority DESC, j.available_at ASC, j.created_at ASC
    FOR UPDATE OF j SKIP LOCKED
    LIMIT 1
)
UPDATE public.jobs AS j
SET state = 'LEASED',
    lease_device_id = $1,
    fence_seq = j.fence_seq + 1,
    lease_expires_at = now() + make_interval(secs => $4),
    attempts = j.attempts + 1,
    stage = 'QUEUED',
    progress_percent = 0,
    -- Event sequences restart with every fence; a previous attempt must not mask this one.
    last_event_seq = -1,
    error = NULL
FROM next_job n
WHERE j.id = n.id
RETURNING j.id, j.workspace_id, j.job_type, j.fence_seq, j.lease_expires_at, j.attempts,
          j.max_attempts, j.priority, j.payload, j.required_capabilities
"""


@dataclass
class _Outcome:
    acked: list[str] = field(default_factory=list)
    rejections: list[EventRejection] = field(default_factory=list)
    finished_jobs: set[UUID] = field(default_factory=set)
    cancel_jobs: set[UUID] = field(default_factory=set)
    last_event_id: Optional[str] = None


def _retry_delay(attempts: int) -> int:
    return min(RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0)), RETRY_MAX_SECONDS)


async def _release_lease(conn: asyncpg.Connection, job_id: UUID, fence: int, reason: str) -> None:
    await conn.execute(
        """
        UPDATE public.job_leases SET released_at = now(), release_reason = $3
        WHERE job_id = $1 AND fence_seq = $2 AND released_at IS NULL
        """,
        job_id, fence, reason,
    )


async def _apply_terminal(conn: asyncpg.Connection, job: asyncpg.Record, ev: WorkerCompletePayload) -> None:
    job_id, fence = job["id"], job["fence_seq"]
    seq = max(ev.seq, job["last_event_seq"])
    common_clear = "lease_device_id = NULL, lease_expires_at = NULL, last_event_seq = $2"

    if ev.type == WorkerEventType.JOB_SUCCEEDED:
        result = {"artifacts": [a.model_dump(mode="json") for a in ev.artifacts], "fence": fence}
        await conn.execute(
            f"""
            UPDATE public.jobs
            SET state = 'SUCCEEDED', stage = $3, progress_percent = 100, result = $4,
                error = NULL, finished_at = now(), {common_clear}
            WHERE id = $1
            """,
            job_id, seq, WorkerStage.COMPLETED.value, result,
        )
        await _release_lease(conn, job_id, fence, "SUCCEEDED")
        return

    error = {"code": ev.error_code, "message": ev.error_message, "fence": fence}
    if ev.type == WorkerEventType.JOB_FAILED:
        if ev.retryable and job["attempts"] < job["max_attempts"]:
            await conn.execute(
                f"""
                UPDATE public.jobs
                SET state = 'RETRY_WAIT', error = $3, available_at = now() + make_interval(secs => $4), {common_clear}
                WHERE id = $1
                """,
                job_id, seq, error, float(_retry_delay(job["attempts"])),
            )
            await _release_lease(conn, job_id, fence, "RETRY")
        else:
            await conn.execute(
                f"""
                UPDATE public.jobs
                SET state = 'FAILED', error = $3, finished_at = now(), {common_clear}
                WHERE id = $1
                """,
                job_id, seq, error,
            )
            await _release_lease(conn, job_id, fence, "FAILED")
        return

    if ev.type == WorkerEventType.JOB_BLOCKED:
        error["blocked_reason"] = ev.blocked_reason.value  # type: ignore[union-attr]
        if ev.blocked_reason == BlockedReason.POLICY:
            # Needs a human; never auto-retried.
            await conn.execute(
                f"UPDATE public.jobs SET state = 'BLOCKED_POLICY', error = $3, {common_clear} WHERE id = $1",
                job_id, seq, error,
            )
        else:
            # Transient environment problems do not consume an attempt.
            state = JobState.BLOCKED_RESOURCE if ev.blocked_reason == BlockedReason.RESOURCE else JobState.BLOCKED_NETWORK
            await conn.execute(
                f"""
                UPDATE public.jobs
                SET state = $3, error = $4, attempts = greatest(attempts - 1, 0),
                    available_at = now() + make_interval(secs => $5), {common_clear}
                WHERE id = $1
                """,
                job_id, seq, state.value, error, float(BLOCKED_RETRY_SECONDS),
            )
        await _release_lease(conn, job_id, fence, "BLOCKED")
        return

    # JOB_CANCELED: the worker acknowledges a cancel (or cancelled locally).
    await conn.execute(
        f"""
        UPDATE public.jobs
        SET state = 'CANCELED', cancel_requested = true, finished_at = now(), {common_clear}
        WHERE id = $1
        """,
        job_id, seq,
    )
    await _release_lease(conn, job_id, fence, "CANCELED")


async def _apply_event(
    conn: asyncpg.Connection, device: DevicePrincipal, ev: WorkerProgress | WorkerCompletePayload, out: _Outcome
) -> None:
    job = await conn.fetchrow(
        """
        SELECT id, state, fence_seq, lease_device_id, last_event_seq, attempts, max_attempts, cancel_requested
        FROM public.jobs
        WHERE id = $1 AND workspace_id = $2
        FOR UPDATE
        """,
        ev.job_id, device.workspace_id,
    )

    # Idempotent redelivery: answer exactly as the first time.
    prior = await conn.fetchrow(
        "SELECT accepted, rejection_code FROM public.job_events WHERE device_id = $1 AND event_id = $2",
        device.device_id, ev.event_id,
    )
    if prior is not None:
        if prior["accepted"]:
            out.acked.append(ev.event_id)
        else:
            out.rejections.append(EventRejection(
                event_id=ev.event_id, code=RejectionCode(prior["rejection_code"]), detail="previously rejected"))
        return

    rejection: Optional[RejectionCode] = None
    detail = ""
    if job is None:
        rejection, detail = RejectionCode.UNKNOWN_JOB, "job does not exist in this workspace"
    elif (
        job["lease_device_id"] != device.device_id
        or job["fence_seq"] != ev.fence
        or job["state"] not in _ACTIVE
    ):
        rejection = RejectionCode.STALE_LEASE
        detail = f"current fence is {job['fence_seq']} (state {job['state']})"

    if rejection is None and job is not None:
        if isinstance(ev, WorkerCompletePayload):
            # Definite publish outcomes first: releasing the lease reconciles whatever is left.
            await publishing.settle(conn, device, job["id"], ev.publish_results)
            await _apply_terminal(conn, job, ev)
            out.finished_jobs.add(ev.job_id)
        elif ev.seq > job["last_event_seq"]:
            await conn.execute(
                """
                UPDATE public.jobs
                SET state = 'RUNNING', stage = $2, progress_percent = $3, last_event_seq = $4,
                    started_at = coalesce(started_at, now())
                WHERE id = $1
                """,
                job["id"], ev.stage.value, ev.progress_percent, ev.seq,
            )
        # else: out-of-order progress for the live fence; acknowledged, not applied.
        if job["cancel_requested"] and ev.job_id not in out.finished_jobs:
            out.cancel_jobs.add(ev.job_id)

    if job is not None:
        await conn.execute(
            """
            INSERT INTO public.job_events
                (device_id, event_id, job_id, workspace_id, fence_seq, seq, event_type, accepted, rejection_code, payload)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """,
            device.device_id, ev.event_id, ev.job_id, device.workspace_id, ev.fence, ev.seq, ev.type.value,
            rejection is None, rejection.value if rejection else None, ev.model_dump(mode="json"),
        )

    if rejection is None:
        out.acked.append(ev.event_id)
        out.last_event_id = ev.event_id
    else:
        out.rejections.append(EventRejection(event_id=ev.event_id, code=rejection, detail=detail))


async def _renew_leases(
    conn: asyncpg.Connection, settings: Settings, device: DevicePrincipal, req: WorkerSyncRequest, out: _Outcome
) -> tuple[list[LeaseGrant], list[WorkerCommand]]:
    grants: list[LeaseGrant] = []
    commands: list[WorkerCommand] = []
    for lease in req.leases:
        if lease.job_id in out.finished_jobs:
            continue
        row = await conn.fetchrow(
            """
            UPDATE public.jobs
            SET lease_expires_at = now() + make_interval(secs => $5)
            WHERE id = $1 AND workspace_id = $2 AND lease_device_id = $3 AND fence_seq = $4
              AND state IN ('LEASED', 'RUNNING')
            RETURNING lease_expires_at, cancel_requested
            """,
            lease.job_id, device.workspace_id, device.device_id, lease.fence, float(settings.lease_ttl_seconds),
        )
        if row is not None:
            await conn.execute(
                "UPDATE public.job_leases SET expires_at = $3 WHERE job_id = $1 AND fence_seq = $2",
                lease.job_id, lease.fence, row["lease_expires_at"],
            )
            grants.append(LeaseGrant(job_id=lease.job_id, fence=lease.fence, expires_at=row["lease_expires_at"]))
            if row["cancel_requested"]:
                out.cancel_jobs.add(lease.job_id)
            continue

        current = await conn.fetchrow(
            "SELECT fence_seq, state FROM public.jobs WHERE id = $1 AND workspace_id = $2",
            lease.job_id, device.workspace_id,
        )
        if current is None:
            reason = "UNKNOWN_JOB"
        elif current["fence_seq"] != lease.fence:
            reason = f"STALE_LEASE: current fence is {current['fence_seq']}"
        else:
            reason = f"JOB_NOT_ACTIVE: job is {current['state']}"
        out.cancel_jobs.discard(lease.job_id)
        commands.append(WorkerCommand(type=CommandType.ABANDON_JOB, job_id=lease.job_id, reason=reason))

    for job_id in sorted(out.cancel_jobs, key=str):
        commands.append(WorkerCommand(type=CommandType.CANCEL_JOB, job_id=job_id, reason="cancel requested by user"))
    return grants, commands


async def _claim(
    conn: asyncpg.Connection, settings: Settings, device: DevicePrincipal, req: WorkerSyncRequest
) -> list[ClaimedJob]:
    if req.claim is None or req.claim.max_jobs == 0 or req.capacity.heavy_slots_free == 0:
        return []
    job_types = sorted({t.value for t in req.claim.job_types})
    claimed: list[ClaimedJob] = []
    for _ in range(min(req.claim.max_jobs, req.capacity.heavy_slots_free)):
        row = await conn.fetchrow(
            CLAIM_SQL, device.device_id, device.workspace_id, job_types, float(settings.lease_ttl_seconds)
        )
        if row is None:
            break
        await conn.execute(
            """
            INSERT INTO public.job_leases (job_id, workspace_id, device_id, fence_seq, expires_at)
            VALUES ($1, $2, $3, $4, $5)
            """,
            row["id"], row["workspace_id"], device.device_id, row["fence_seq"], row["lease_expires_at"],
        )
        claimed.append(ClaimedJob(
            job_id=row["id"], workspace_id=row["workspace_id"], job_type=row["job_type"], fence=row["fence_seq"],
            lease_expires_at=row["lease_expires_at"], attempt=row["attempts"], max_attempts=row["max_attempts"],
            priority=row["priority"], payload=row["payload"],
            required_capabilities=list(row["required_capabilities"] or []),
            publish_intents=await publishing.grant_for_claim(conn, device, row["id"], row["payload"]),
        ))
    return claimed


def validate_envelope(device: DevicePrincipal, req: WorkerSyncRequest) -> None:
    if req.protocol_version != PROTOCOL_VERSION:
        raise ApiError(400, ApiErrorCode.PROTOCOL_VERSION_UNSUPPORTED,
                       f"protocol_version {req.protocol_version} is not supported (expected {PROTOCOL_VERSION})")
    if req.device_id != device.device_id:
        raise forbidden("device_id does not match the authenticated worker token")


async def process_sync(
    conn: asyncpg.Connection, settings: Settings, device: DevicePrincipal, req: WorkerSyncRequest
) -> dict[str, Any]:
    """Run one sync inside the caller's transaction and return the JSON-ready response body
    (without the realtime grant, which is minted fresh per delivery)."""
    validate_envelope(device, req)
    out = _Outcome()

    await conn.execute(
        """
        UPDATE public.devices
        SET last_seen_at = now(), worker_version = $2, capacity = $3, realtime_connected = $4,
            capabilities = coalesce($5, capabilities)
        WHERE id = $1
        """,
        device.device_id, req.heartbeat.worker_version, req.capacity.model_dump(mode="json"),
        req.heartbeat.realtime_connected, req.capabilities,
    )

    for ev in sorted(req.events, key=lambda e: (str(e.job_id), e.seq, e.event_id)):
        await _apply_event(conn, device, ev, out)

    # Renew first: a lease that lapsed but was never re-granted still has an unchanged
    # fence, so its holder is provably the only one and may keep it.
    grants, commands = await _renew_leases(conn, settings, device, req, out)

    # Return genuinely abandoned leases in this workspace to the queue before claiming.
    await conn.execute("SELECT count(*) FROM public.ytc_reap_expired_leases($1)", device.workspace_id)

    claimed = await _claim(conn, settings, device, req)

    busy = bool(grants or claimed)
    if busy:
        next_sync = 30
    elif req.heartbeat.realtime_connected:
        next_sync = 60
    else:
        next_sync = 15

    response = WorkerSyncResponse(
        server_time=datetime.now(timezone.utc),
        cursor=out.last_event_id or req.cursor,
        acked_event_ids=out.acked,
        rejected_event_ids=[r.event_id for r in out.rejections],
        rejections=out.rejections,
        leases=grants,
        claimed_jobs=claimed,
        commands=commands,
        next_sync_seconds=next_sync,
        policy_version=POLICY_VERSION,
        realtime=None,
    )
    return response.model_dump(mode="json")
