"""Durable Edge Sync Loop & Command Dispatcher (Architecture V3.1, §3 & §6).

Manages the outbound HTTPS POST /worker/sync loop, lease renewals, outbox draining,
job claims and commands.

Two rules keep it correct under failure:
  * An unanswered request is resent byte-for-byte with the same Idempotency-Key, even
    across a restart, until the cloud gives a definitive answer.
  * A lease belongs to one :class:`JobRun`. A run frees its slot only after its
    processes are gone, and can only ever remove itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import secrets
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from uuid import UUID

import httpx
from pydantic import ValidationError

from ytc_protocol.job_spec import JobSpec
from ytc_protocol.worker_protocol import (
    IDEMPOTENCY_HEADER,
    PROTOCOL_VERSION,
    WORKER_TOKEN_HEADER,
    BatteryState,
    BlockedReason,
    ClaimedJob,
    CommandType,
    NetworkMode,
    PublishIntentGrant,
    PublishState,
    RealtimeGrant,
    WorkerCapacity,
    WorkerClaimRequest,
    WorkerCommand,
    WorkerHeartbeat,
    WorkerSyncRequest,
    WorkerSyncResponse,
)

from .db import EdgeDatabase
from .executor import JobCancelled, JobExecutionError, JobExecutor, settle_publish_intents
from .realtime import RealtimeClient
from .router import BackendRouter

logger = logging.getLogger("ytc.edge.sync")

MAX_EVENTS_PER_SYNC = 200
#: A replayed claim older than this may already have been re-leased; let it expire instead.
REPLAY_CLAIM_MAX_AGE_S = 90.0
_RETRYABLE_STATUS = (408, 425, 429)


def battery_state() -> BatteryState:
    if sys.platform != "win32":
        return BatteryState.UNKNOWN
    import ctypes

    class SystemPowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_ubyte),
            ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte),
            ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    status = SystemPowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return BatteryState.UNKNOWN
    return {0: BatteryState.BATTERY, 1: BatteryState.AC_POWER}.get(status.ACLineStatus, BatteryState.UNKNOWN)


@dataclass(eq=False)
class JobRun:
    """One execution of one job under one fence."""

    job_id: UUID
    fence: int
    payload: Dict[str, Any]
    publish_intents: List[PublishIntentGrant] = field(default_factory=list)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    #: True when the cloud no longer considers this run the holder: report nothing.
    abandoned: bool = False
    task: Optional["asyncio.Task[None]"] = None


class SyncLoop:
    """Manages the synchronization state machine between Edge and Cloud."""

    def __init__(
        self,
        api_url: str,
        device_id: UUID,
        worker_token: str,
        db: EdgeDatabase,
        router: BackendRouter,
        executor: JobExecutor,
        realtime_client: Optional[RealtimeClient] = None,
        workspace_id: Optional[UUID] = None,
        network_mode: NetworkMode = NetworkMode.UNMETERED,
        on_realtime_grant: Optional[Callable[[RealtimeGrant], None]] = None,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.device_id = device_id
        self.worker_token = worker_token
        self.db = db
        self.router = router
        self.executor = executor
        self.realtime = realtime_client
        self.workspace_id = workspace_id
        self.network_mode = network_mode
        self._on_realtime_grant = on_realtime_grant

        self._running = False
        self._sync_event = asyncio.Event()
        #: Every run whose processes may still be alive, including abandoned ones.
        self._runs: List[JobRun] = []
        self._start_time = time.monotonic()
        self._batch_limit = MAX_EVENTS_PER_SYNC
        self._last_prune = 0.0

    # ------------------------------------------------------------------ views

    @property
    def _active_leases(self) -> Dict[UUID, int]:
        """Leases this node still claims to hold: job_id -> fence."""
        return {run.job_id: run.fence for run in self._runs if not run.abandoned}

    @property
    def _pending_idempotency_key(self) -> Optional[str]:
        pending = self.db.load_pending_sync()
        return pending[0] if pending else None

    def trigger_wake(self) -> None:
        """Called by Realtime listener to trigger immediate outbox drain and claim."""
        self._sync_event.set()

    def get_capacity(self) -> WorkerCapacity:
        return WorkerCapacity(
            # Abandoned runs count until their processes are gone.
            heavy_slots_free=max(0, 1 - len(self._runs)),
            battery_state=battery_state(),
            network_mode=self.network_mode,
            free_disk_gb=round(shutil.disk_usage(self.db.path.parent).free / (1024**3), 1),
        )

    def get_heartbeat(self) -> WorkerHeartbeat:
        return WorkerHeartbeat(
            worker_version="3.1.0",
            uptime_seconds=int(time.monotonic() - self._start_time),
            active_job_ids=list(self._active_leases),
            realtime_connected=bool(self.realtime and self.realtime.connected),
        )

    # ------------------------------------------------------------------ main loop

    async def run(self) -> None:
        """Main sync loop honoring next_sync_seconds and exponential backoff."""
        self._running = True
        failures = 0
        interval = 0.0  # sync immediately on start: it also delivers the realtime grant
        logger.info("Starting edge sync loop pointed at %s", self.api_url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            while self._running:
                try:
                    await asyncio.wait_for(self._sync_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
                self._sync_event.clear()
                if not self._running:
                    break
                try:
                    interval = await self._perform_sync(client)
                    failures = 0
                except Exception as exc:  # noqa: BLE001 - the daemon must survive anything
                    failures += 1
                    interval = self._backoff(failures, exc)
                    logger.warning("sync failed (attempt %d), next in %.1fs: %s", failures, interval, exc)
        await self._shutdown()

    @staticmethod
    def _backoff(failures: int, exc: Exception) -> float:
        if isinstance(exc, httpx.HTTPStatusError):
            retry_after = exc.response.headers.get("retry-after", "")
            if exc.response.status_code == 429 and retry_after.isdigit():
                return max(1.0, float(retry_after))
        return min(15.0 * (2 ** min(failures - 1, 3)), 60.0) * random.uniform(0.8, 1.2)

    async def _shutdown(self) -> None:
        """Stop local work; leases lapse naturally and the jobs resume from checkpoints."""
        runs = list(self._runs)
        for run in runs:
            run.abandoned = True
            run.cancelled.set()
        await asyncio.gather(*(r.task for r in runs if r.task), return_exceptions=True)

    async def _build_request(self) -> bytes:
        capacity = self.get_capacity()
        if time.monotonic() - self._last_prune > 6 * 3600:
            self._last_prune = time.monotonic()
            await asyncio.to_thread(self.db.prune)
        request = WorkerSyncRequest(
            protocol_version=PROTOCOL_VERSION,
            device_id=self.device_id,
            capacity=capacity,
            heartbeat=self.get_heartbeat(),
            leases=[{"job_id": job_id, "fence": fence} for job_id, fence in self._active_leases.items()],  # type: ignore[misc]
            events=await asyncio.to_thread(self.db.fetch_deliverable_events, self._batch_limit),  # type: ignore[arg-type]
            claim=WorkerClaimRequest(max_jobs=1) if capacity.heavy_slots_free > 0 else None,
            capabilities=await asyncio.to_thread(self.router.get_supported_capabilities),
        )
        return json.dumps(request.model_dump(mode="json")).encode("utf-8")

    async def _perform_sync(self, client: httpx.AsyncClient) -> float:
        """Send one logical sync (or resend the unanswered one) and apply the response."""
        pending = self.db.load_pending_sync()
        if pending is None:
            pending = (f"idem-{secrets.token_hex(16)}", await self._build_request(), time.time())
            self.db.save_pending_sync(*pending)
        key, body, created_at = pending

        resp = await client.post(
            f"{self.api_url}/api/v1/worker/sync",
            content=body,
            headers={WORKER_TOKEN_HEADER: self.worker_token, IDEMPOTENCY_HEADER: key, "Content-Type": "application/json"},
        )
        status = resp.status_code
        if status >= 400:
            if status < 500 and status not in _RETRYABLE_STATUS:
                # Definitive refusal: resending identical bytes can never succeed.
                self.db.clear_pending_sync()
                self._shrink_after_refusal(status, body)
            resp.raise_for_status()

        sync_resp = WorkerSyncResponse.model_validate(resp.json())
        self.db.clear_pending_sync()
        self._batch_limit = min(self._batch_limit * 2, MAX_EVENTS_PER_SYNC)

        self.db.mark_events_acked(sync_resp.acked_event_ids)
        self.db.quarantine_events(list(sync_resp.rejections))
        if sync_resp.realtime:
            if self.realtime:
                self.realtime.update_grant(sync_resp.realtime)
            if self._on_realtime_grant:
                self._on_realtime_grant(sync_resp.realtime)
        for command in sync_resp.commands:
            await self._handle_command(command)

        replayed = resp.headers.get("Idempotent-Replayed") == "true"
        for job in sync_resp.claimed_jobs:
            if replayed and time.time() - created_at > REPLAY_CLAIM_MAX_AGE_S:
                logger.warning("ignoring stale replayed claim of job %s; its lease will expire", job.job_id)
                continue
            self._claim_received(job)
        return 1.0 if len(sync_resp.acked_event_ids) >= self._batch_limit else float(sync_resp.next_sync_seconds)

    def _shrink_after_refusal(self, status: int, body: bytes) -> None:
        """Isolate an event the cloud refuses by halving the batch; dead-letter it once it is alone."""
        if status not in (400, 413, 422):
            return
        events = json.loads(body).get("events", [])
        if len(events) > 1:
            self._batch_limit = max(1, len(events) // 2)
        elif len(events) == 1:
            logger.error("cloud refused event %s (HTTP %d); dead-lettering it", events[0]["event_id"], status)
            self.db.quarantine_events([{"event_id": events[0]["event_id"], "code": f"HTTP_{status}"}])
            self._batch_limit = MAX_EVENTS_PER_SYNC

    # ------------------------------------------------------------------ commands

    async def _handle_command(self, cmd: WorkerCommand) -> None:
        """Stop the run. Its slot, lease and terminal event are handled when it has really ended."""
        logger.info("Received command %s for job %s: %s", cmd.type.value, cmd.job_id, cmd.reason)
        for run in self._runs:
            if run.job_id == cmd.job_id and not run.abandoned:
                if cmd.type == CommandType.ABANDON_JOB:
                    run.abandoned = True
                run.cancelled.set()

    # ------------------------------------------------------------------ execution

    def _claim_received(self, job: ClaimedJob) -> None:
        self._dispatch_job(job.job_id, job.fence, job.payload, job.publish_intents)

    def _dispatch_job(self, job_id: UUID, fence: int, payload: Dict[str, Any],
                      publish_intents: Optional[List[PublishIntentGrant]] = None) -> None:
        """Launch background execution task for a newly claimed job."""
        if any(r.job_id == job_id and r.fence == fence for r in self._runs):
            return  # replayed response for a run that already exists
        predecessors = [r for r in self._runs if r.job_id == job_id]
        for old in predecessors:
            old.abandoned = True  # a newer fence supersedes it
            old.cancelled.set()
        run = JobRun(job_id, fence, payload, list(publish_intents or []))
        self._runs.append(run)
        self.db.save_job(str(job_id), fence, payload, state="RUNNING")
        run.task = asyncio.create_task(self._execute(run, predecessors))

    async def _execute(self, run: JobRun, predecessors: List[JobRun]) -> None:
        try:
            # Never share a work directory with a previous run that is still dying.
            await asyncio.gather(*(p.task for p in predecessors if p.task), return_exceptions=True)
            event, state = await self._outcome(run)
            if run.abandoned:
                logger.info("job %s fence %d was abandoned; reporting nothing", run.job_id, run.fence)
                self.db.update_job_state(str(run.job_id), "ABANDONED")
            else:
                self.db.finish_job(event, state)
        except Exception:
            logger.exception("job %s: could not record its outcome", run.job_id)
        finally:
            self._runs.remove(run)  # identity-based: can only remove itself
            self._sync_event.set()

    async def _outcome(self, run: JobRun) -> tuple[Dict[str, Any], str]:
        base: Dict[str, Any] = {"job_id": str(run.job_id), "fence": run.fence}
        failure: Optional[JobExecutionError] = None
        artifacts: List[Any] = []
        try:
            spec = JobSpec.model_validate(run.payload)
            artifacts = await self.executor.execute_job(
                str(run.job_id), run.fence, spec, cancelled_event=run.cancelled, publish_intents=run.publish_intents
            )
        except JobExecutionError as exc:
            failure = exc
        except ValidationError as exc:
            failure = JobExecutionError(f"payload is not a valid JobSpec ({exc.error_count()} errors)",
                                        error_code="INVALID_JOBSPEC", retryable=False)
        except Exception as exc:  # noqa: BLE001
            logger.exception("job %s crashed", run.job_id)
            failure = JobExecutionError(f"{type(exc).__name__}: {exc}", error_code="EDGE_INTERNAL_ERROR")

        results = settle_publish_intents(self.db, run.publish_intents)
        if results:
            base["publish_results"] = [r.model_dump(mode="json") for r in results]
        unresolved = any(r.state == PublishState.RECONCILE_REQUIRED for r in results)

        if failure is None:
            return {**base, "type": "JOB_SUCCEEDED", "artifacts": [a.model_dump(mode="json") for a in artifacts]}, "SUCCEEDED"
        logger.error("job %s ended: %s", run.job_id, failure)
        message = str(failure)[:500]
        if unresolved:
            # A post may be live. Never retried automatically; a reconcile job or a human decides.
            return {**base, "type": "JOB_BLOCKED", "blocked_reason": BlockedReason.POLICY.value,
                    "error_code": "OUTCOME_UNKNOWN", "error_message": message}, "BLOCKED"
        if isinstance(failure, JobCancelled):
            return {**base, "type": "JOB_CANCELED"}, "CANCELED"
        if failure.blocked_reason is not None:
            return {**base, "type": "JOB_BLOCKED", "blocked_reason": failure.blocked_reason.value,
                    "error_code": failure.error_code, "error_message": message}, "BLOCKED"
        return {**base, "type": "JOB_FAILED", "error_code": failure.error_code, "error_message": message,
                "retryable": failure.retryable}, "FAILED"

    def stop(self) -> None:
        self._running = False
        self._sync_event.set()
