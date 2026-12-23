"""JobSpec DAG Executor and Hardware Pipeline Coordinator (Architecture V3.1, §5.3 & §6).

Executes DAG steps in dependency order, serializes GPU-exclusive stages (protecting
the 4 GB VRAM budget), enforces each step's deadline, and resumes after a crash only
from steps whose artifacts still hash to what was recorded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from ytc_protocol.job_spec import JobSpec, StepSpec
from ytc_protocol.worker_protocol import (
    CLIP_ID_PATTERN,
    ArtifactManifest,
    BlockedReason,
    PublishIntentGrant,
    PublishResult,
    PublishState,
    WorkerStage,
    find_credential,
)

from .backend_api import ArtifactInfo, StepContext, StepResult
from .db import EdgeDatabase
from .files import sha256_file
from .ingest import IngestError, fetch_source
from .power import acquire_system_power_lock, release_system_power_lock
from .procs import ProcessCancelled
from .router import BackendRouter

logger = logging.getLogger("ytc.edge.executor")

_INPUT_REF_PATTERN = re.compile(r"^[@$]steps\.([a-z0-9_-]+)\.outputs\.([a-zA-Z0-9_.-]+)$")
_SOURCE_REF_PATTERN = re.compile(r"^[@$]source(?:\.([a-zA-Z0-9_]+))?$")
_CLIP_ID_RE = re.compile(CLIP_ID_PATTERN)
_CHECKPOINT_VERSION = 2


class JobExecutionError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = "STEP_FAILED",
        retryable: bool = True,
        blocked_reason: Optional[BlockedReason] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable
        self.blocked_reason = blocked_reason


class JobCancelled(JobExecutionError):
    def __init__(self, job_id: str) -> None:
        super().__init__(f"Job {job_id} cancelled by operator", error_code="CANCELLED", retryable=False)


def capability_to_stage(cap: str) -> WorkerStage:
    """Map capability to a canonical protocol WorkerStage."""
    prefixes = (
        ("asr.", WorkerStage.TRANSCRIBING),
        ("vision.face", WorkerStage.ANALYZING),
        ("vision.reframe", WorkerStage.REFRAMING),
        ("llm.", WorkerStage.SELECTING),
        ("captions.", WorkerStage.CAPTIONING),
        ("media.proxy", WorkerStage.PREVIEW_UPLOAD),
        ("media.probe", WorkerStage.ANALYZING),
        ("publish.", WorkerStage.PUBLISHING),
        ("reconcile.", WorkerStage.RECONCILING),
    )
    return next((stage for prefix, stage in prefixes if cap.startswith(prefix)), WorkerStage.RENDERING)


def topological_sort_steps(steps: List[StepSpec]) -> List[StepSpec]:
    """Sort DAG steps topologically with cycle and missing dependency detection."""
    step_map = {s.id: s for s in steps}
    visited: Dict[str, int] = {}  # 0: unvisited, 1: visiting, 2: visited
    order: List[StepSpec] = []

    def visit(step_id: str) -> None:
        if step_id not in step_map:
            raise JobExecutionError(f"Step depends on unknown step '{step_id}'", retryable=False)
        state = visited.get(step_id, 0)
        if state == 1:
            raise JobExecutionError(f"Cycle detected in JobSpec DAG involving step '{step_id}'", retryable=False)
        if state == 0:
            visited[step_id] = 1
            for dep in step_map[step_id].depends_on:
                visit(dep)
            visited[step_id] = 2
            order.append(step_map[step_id])

    for s in steps:
        visit(s.id)
    return order


def settle_publish_intents(db: EdgeDatabase, grants: Iterable[PublishIntentGrant]) -> List[PublishResult]:
    """Derive every publish outcome from durable local state, never from in-memory control flow."""
    results: List[PublishResult] = []
    for grant in grants:
        local = db.get_publish_intent(str(grant.intent_id))
        if local is None:
            # Nothing was ever started here. For a reconcile grant that proves nothing:
            # another workstation may have sent it.
            state = PublishState.APPROVED if grant.state == PublishState.APPROVED else PublishState.RECONCILE_REQUIRED
        else:
            state = {
                "PUBLISHED": PublishState.PUBLISHED,
                "NOT_SENT": PublishState.APPROVED,
                "INITIALIZING": PublishState.APPROVED,
            }.get(local["state"], PublishState.RECONCILE_REQUIRED)
        provider_id = (local or {}).get("detail", {}).get("provider_id")
        results.append(PublishResult(intent_id=grant.intent_id, state=state,
                                     provider_video_id=str(provider_id)[:128] if provider_id else None))
    return results


class JobExecutor:
    """Executes JobSpec DAGs with checkpointing and hardware resource governance."""

    def __init__(
        self,
        db: EdgeDatabase,
        router: BackendRouter,
        workdir_root: Optional[Path] = None,
        gpu_concurrency: int = 1,
        media_root: Optional[Path] = None,
    ) -> None:
        self.db = db
        self.router = router
        self.workdir_root = workdir_root or (db.path.parent / "work")
        self.workdir_root.mkdir(parents=True, exist_ok=True)
        #: The operator's own media library: the only place ``local_ref`` may point.
        self.media_root = (media_root or (db.path.parent / "media")).resolve()
        self.media_root.mkdir(parents=True, exist_ok=True)
        self.gpu_semaphore = asyncio.Semaphore(gpu_concurrency)
        self._active_jobs: Set[str] = set()

    # ------------------------------------------------------------------ inputs

    def _resolve_value(self, value: Any, step_outputs: Mapping[str, Mapping[str, Any]], workdir: Path) -> Any:
        if isinstance(value, dict):
            return {k: self._resolve_value(v, step_outputs, workdir) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve_value(v, step_outputs, workdir) for v in value]
        if not isinstance(value, str):
            return value
        text = value.replace("{workdir}", str(workdir))
        source = _SOURCE_REF_PATTERN.match(text)
        if source:
            prop = source.group(1) or "path"
            outputs = step_outputs.get("@source", {})
            if prop not in outputs:
                raise JobExecutionError(f"Source property '{prop}' is not available", retryable=False)
            return outputs[prop]
        ref = _INPUT_REF_PATTERN.match(text)
        if ref:
            step_id, key = ref.groups()
            outputs = step_outputs.get(step_id, {})
            if key not in outputs:
                raise JobExecutionError(f"Step output reference '{value}' could not be resolved", retryable=False)
            return outputs[key]
        return text

    def _resolve_inputs(self, raw_inputs: Dict[str, Any], step_outputs: Mapping[str, Mapping[str, Any]],
                        workdir: Path) -> Dict[str, Any]:
        """Resolve '@steps.<id>.outputs.<key>', '@source[.prop]' and '{workdir}' references."""
        return {k: self._resolve_value(v, step_outputs, workdir) for k, v in raw_inputs.items()}

    def _resolve_local_ref(self, uri: str) -> Path:
        name = uri[len("ref://"):] if uri.startswith("ref://") else uri
        path = (self.media_root / name).resolve()
        if Path(name).is_absolute() or not path.is_relative_to(self.media_root):
            raise JobExecutionError("local_ref must name a file inside this workstation's media library",
                                    error_code="SOURCE_FORBIDDEN", retryable=False)
        if not path.is_file():
            raise JobExecutionError(f"local_ref '{name}' is not in this workstation's media library",
                                    error_code="SOURCE_NOT_FOUND", retryable=False)
        return path

    async def _acquire_source(self, job_id: str, fence: int, spec: JobSpec, workdir: Path,
                              cancelled: asyncio.Event) -> Optional[Dict[str, Any]]:
        """Fetch the source only when some step actually uses it."""
        if spec.source is None or not re.search(r"[@$]source\b", json.dumps([s.inputs for s in spec.steps])):
            return None
        if spec.source.kind == "local_ref":
            return {"path": str(self._resolve_local_ref(spec.source.uri))}
        dest = workdir / "source.media"
        if not dest.is_file():  # exists only after a verified, atomic promotion
            def report(pct: int, message: str) -> None:
                self.db.commit_stage_progress(job_id, fence, WorkerStage.DOWNLOADING.value, pct, message)

            try:
                await fetch_source(spec.source.uri, dest, cancelled=cancelled, progress=report)
            except ProcessCancelled:
                raise JobCancelled(job_id) from None
            except IngestError as exc:
                raise JobExecutionError(f"Source download failed: {exc}", error_code="SOURCE_FAILED",
                                        retryable=exc.retryable) from exc
            except ValueError as exc:  # SSRF / URL policy
                raise JobExecutionError(f"Source URL refused: {exc}", error_code="SOURCE_FORBIDDEN",
                                        retryable=False) from exc
            except Exception as exc:  # network trouble
                raise JobExecutionError(f"Source download failed: {type(exc).__name__}: {exc}",
                                        error_code="SOURCE_FAILED") from exc
        return {"path": str(dest)}

    # ------------------------------------------------------------------ checkpoints

    @staticmethod
    def _checkpoint_valid(checkpoint: Any) -> bool:
        """True only if every artifact the step produced is still byte-identical on disk."""
        if not isinstance(checkpoint, dict) or checkpoint.get("v") != _CHECKPOINT_VERSION:
            return False
        try:
            return all(sha256_file(a["path"]) == a["sha256"] for a in checkpoint["artifacts"])
        except (OSError, KeyError, TypeError):
            return False

    @staticmethod
    def _manifest(artifact: Mapping[str, Any]) -> Optional[ArtifactManifest]:
        if not artifact.get("is_video") or not _CLIP_ID_RE.match(artifact["clip_id"]):
            return None
        return ArtifactManifest(**{k: artifact[k] for k in ("clip_id", "sha256", "duration_s", "width", "height", "byte_size")})

    # ------------------------------------------------------------------ execution

    async def execute_job(
        self,
        job_id: str,
        fence: int,
        spec: JobSpec,
        cancelled_event: Optional[asyncio.Event] = None,
        publish_intents: Iterable[PublishIntentGrant] = (),
    ) -> List[ArtifactManifest]:
        """Execute a full JobSpec DAG from start to finish."""
        cancelled = cancelled_event or asyncio.Event()
        workdir = (self.workdir_root / job_id).resolve()
        acquire_system_power_lock()
        self._active_jobs.add(job_id)
        stage = [WorkerStage.RUNNING]
        ctx: Optional[StepContext] = None
        produced: List[Dict[str, Any]] = []

        def on_promote(info: ArtifactInfo) -> None:
            self.db.record_artifact(
                clip_id=info.clip_id, job_id=job_id, sha256=info.sha256, path=str(info.path),
                duration_s=info.duration_s, width=info.width, height=info.height, byte_size=info.byte_size,
            )
            produced.append({
                "clip_id": info.clip_id, "path": str(info.path), "sha256": info.sha256, "duration_s": info.duration_s,
                "width": info.width, "height": info.height, "byte_size": info.byte_size, "is_video": info.is_video,
            })

        try:
            where = find_credential(spec.model_dump(mode="json"))
            if where:
                raise JobExecutionError(f"job payload contains a credential at {where}; refusing to run it",
                                        error_code="CREDENTIAL_IN_PAYLOAD", retryable=False,
                                        blocked_reason=BlockedReason.POLICY)
            if cancelled.is_set():
                raise JobCancelled(job_id)

            workdir.mkdir(parents=True, exist_ok=True)
            for leftover in workdir.glob("*.part"):
                if leftover.is_dir():
                    shutil.rmtree(leftover, ignore_errors=True)
                else:
                    leftover.unlink(missing_ok=True)

            order = topological_sort_steps(spec.steps)
            checkpoints = self.db.get_all_stage_checkpoints(job_id)
            outputs: Dict[str, Dict[str, Any]] = {}
            manifests: Dict[str, ArtifactManifest] = {}
            reused: Set[str] = set()

            def collect(artifacts: Iterable[Mapping[str, Any]]) -> None:
                for artifact in artifacts:
                    manifest = self._manifest(artifact)
                    if manifest:
                        manifests[manifest.clip_id] = manifest

            for step in order:
                # A step is reusable only if everything it depends on was reused too.
                if all(dep in reused for dep in step.depends_on) and await asyncio.to_thread(
                    self._checkpoint_valid, checkpoints.get(step.id)
                ):
                    reused.add(step.id)
                    outputs[step.id] = checkpoints[step.id]["outputs"]
                    collect(checkpoints[step.id]["artifacts"])
            stale = [sid for sid in checkpoints if sid not in reused]
            if stale:
                logger.warning("job %s: recomputing %s (missing, changed or dependent on changed output)", job_id, stale)
                self.db.delete_checkpoints(job_id, stale)

            if len(reused) < len(order):
                source = await self._acquire_source(job_id, fence, spec, workdir, cancelled)
                if source is not None:
                    outputs["@source"] = source

            ctx = StepContext(
                job_id=job_id, fence=fence, workdir=workdir,
                on_progress=lambda pct, msg: self._report(job_id, fence, stage[0], pct, msg),
                cancelled_event=cancelled, on_artifact_promote=on_promote, db=self.db, media_root=self.media_root,
                publish_intents={str(g.intent_id): g for g in publish_intents},
            )

            for index, step in enumerate(order):
                if cancelled.is_set():
                    raise JobCancelled(job_id)
                if step.id in reused:
                    logger.info("job %s: step '%s' verified on disk, resuming past it", job_id, step.id)
                    continue
                stage[0] = capability_to_stage(step.capability)
                self._report(job_id, fence, stage[0], int(index / len(order) * 100),
                             f"Starting step '{step.id}' ({step.capability})")
                resolved = step.model_copy(update={"inputs": self._resolve_inputs(step.inputs, outputs, workdir)})
                produced.clear()
                result = await self._run_step(job_id, resolved, ctx)
                outputs[step.id] = result.outputs
                collect(produced)
                self.db.commit_stage_progress(
                    job_id, fence, stage[0].value, int((index + 1) / len(order) * 100), f"Completed step '{step.id}'",
                    checkpoint_data={"v": _CHECKPOINT_VERSION, "outputs": result.outputs, "artifacts": list(produced)},
                    stage_name=step.id,
                )

            self.db.commit_stage_progress(job_id, fence, WorkerStage.COMPLETED.value, 100, "All steps completed")
            return list(manifests.values())
        finally:
            if ctx is not None:
                await ctx.aclose()
            self._active_jobs.discard(job_id)
            if not self._active_jobs:
                release_system_power_lock()

    def _report(self, job_id: str, fence: int, stage: WorkerStage, pct: int, message: str) -> None:
        self.db.commit_stage_progress(job_id, fence, stage.value, pct, message)

    async def _run_step(self, job_id: str, step: StepSpec, ctx: StepContext) -> StepResult:
        try:
            backend = await asyncio.to_thread(self.router.resolve, step)
        except (ValueError, RuntimeError) as exc:
            raise JobExecutionError(f"Step '{step.id}': {exc}", error_code="NO_BACKEND") from exc

        ctx.step_timeout_s = float(step.timeout_s)

        async def run() -> StepResult:
            # The deadline covers work, not the wait for the GPU.
            return await asyncio.wait_for(backend.run(step, ctx), timeout=step.timeout_s)

        try:
            if step.gpu_exclusive:
                async with self.gpu_semaphore:
                    result = await run()
            else:
                result = await run()
        except asyncio.TimeoutError:
            raise JobExecutionError(f"Step '{step.id}' exceeded its {step.timeout_s}s deadline",
                                    error_code="STEP_TIMEOUT") from None
        except ProcessCancelled:
            raise JobCancelled(job_id) from None
        except (ValueError, FileNotFoundError) as exc:  # invalid inputs do not improve with retries
            raise JobExecutionError(f"Step '{step.id}' failed: {exc}", error_code="INVALID_INPUT", retryable=False) from exc

        if ctx.cancelled.is_set() and result.status != "completed":
            raise JobCancelled(job_id)
        if result.status != "completed":
            raise JobExecutionError(f"Step '{step.id}' failed: {result.error}", error_code=result.error_code,
                                    retryable=result.retryable, blocked_reason=result.blocked_reason)
        return result
