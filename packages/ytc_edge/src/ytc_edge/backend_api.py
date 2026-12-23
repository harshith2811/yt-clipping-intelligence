"""Backend Plugin API and Execution Context (Architecture V3.1, §5.4).

Defines the contract between the edge runner engine and modular compute/rendering backends.
Backends interact with the outside world exclusively through StepContext.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Protocol, Type, runtime_checkable

import httpx
from pydantic import BaseModel

from ytc_protocol.job_spec import StepSpec
from ytc_protocol.worker_protocol import BlockedReason, PublishIntentGrant, PublishResult

from .files import atomic_promote, sha256_file, validate_safe_name
from .keychain import load_secret
from .media import verify_video
from .procs import run_process
from .ssrf import create_safe_client

logger = logging.getLogger("ytc.edge.backend_api")

DEFAULT_STEP_TIMEOUT_S = 300.0


@dataclass
class ProbeResult:
    name: str
    available: bool
    capabilities: List[str]
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class StepResult:
    step_id: str
    status: Literal["completed", "failed", "cancelled"]
    outputs: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    #: Machine-readable failure classification for the cloud.
    error_code: str = "STEP_FAILED"
    retryable: bool = True
    #: When set, the job is reported as JOB_BLOCKED instead of JOB_FAILED.
    blocked_reason: Optional[BlockedReason] = None
    publish_results: List[PublishResult] = field(default_factory=list)


@dataclass
class ArtifactInfo:
    clip_id: str
    path: Path
    sha256: str
    duration_s: float
    width: int
    height: int
    byte_size: int
    #: True only when a real video stream was verified; only these reach the cloud manifest.
    is_video: bool = False


class ArtifactManager:
    """Manages transactional .part files and verified atomic promotions."""

    def __init__(self, workdir: Path, on_promote: Optional[Callable[[ArtifactInfo], None]] = None) -> None:
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.on_promote = on_promote

    def _inside(self, name: str) -> Path:
        path = (self.workdir / name).resolve()
        if not path.is_relative_to(self.workdir):
            raise ValueError(f"Path traversal detected: {name!r} escapes the work directory")
        return path

    def open_part(self, name: str) -> Path:
        """Return the .part path for writing an in-progress artifact, guarded against path traversal."""
        return self._inside(f"{validate_safe_name(name)}.part")

    def promote(
        self,
        name: str,
        verify: Literal["sha256", "ffprobe"] = "sha256",
        clip_id: Optional[str] = None,
    ) -> ArtifactInfo:
        """Verify ``{name}.part`` and atomically rename it to ``{name}``. Verification failure is fatal."""
        part_path = self.open_part(name)
        final_path = self._inside(name)
        if not part_path.is_file():
            raise FileNotFoundError(f"Cannot promote non-existent part file: {part_path.name}")
        size = part_path.stat().st_size
        if size == 0:
            raise ValueError(f"Refusing to promote empty artifact: {part_path.name}")

        media = verify_video(part_path) if verify == "ffprobe" else None
        digest = sha256_file(part_path)
        atomic_promote(part_path, final_path)
        info = ArtifactInfo(
            clip_id=clip_id or name.split(".")[0],
            path=final_path,
            sha256=digest,
            duration_s=media.duration_s if media else 0.0,
            width=media.width if media else 0,
            height=media.height if media else 0,
            byte_size=size,
            is_video=media is not None,
        )
        if self.on_promote:
            self.on_promote(info)
        return info


class SecretProvider:
    """Safe secret lookup for backend tasks."""

    def get(self, name: str) -> Optional[str]:
        return load_secret(name)


class StepContext:
    """Isolated execution context supplied to each backend invocation."""

    def __init__(
        self,
        job_id: str,
        fence: int,
        workdir: Path,
        on_progress: Callable[[int, str], None],
        cancelled_event: Optional[asyncio.Event] = None,
        on_artifact_promote: Optional[Callable[[ArtifactInfo], None]] = None,
        db: Optional[Any] = None,
        media_root: Optional[Path] = None,
        publish_intents: Optional[Mapping[str, PublishIntentGrant]] = None,
    ) -> None:
        self.job_id = job_id
        self.fence = fence
        self.workdir = Path(workdir).resolve()
        self.media_root = Path(media_root).resolve() if media_root else None
        self._on_progress = on_progress
        self.cancelled = cancelled_event or asyncio.Event()
        self.artifacts = ArtifactManager(workdir, on_promote=on_artifact_promote)
        self.secrets = SecretProvider()
        self.db = db
        self.publish_intents: Mapping[str, PublishIntentGrant] = publish_intents or {}
        #: Hard deadline of the running step, set by the executor.
        self.step_timeout_s: float = DEFAULT_STEP_TIMEOUT_S
        self._http: Optional[httpx.AsyncClient] = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = create_safe_client()
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    def resolve_input(self, value: Any) -> Path:
        """Resolve a job-supplied path. It must stay inside the work directory or the media library."""
        if not isinstance(value, (str, Path)) or not str(value):
            raise ValueError("input path is missing")
        candidate = Path(value)
        path = (candidate if candidate.is_absolute() else self.workdir / candidate).resolve()
        roots = [self.workdir] + ([self.media_root] if self.media_root else [])
        if not any(path.is_relative_to(root) for root in roots):
            raise ValueError("input path is outside the job's work directory and the media library")
        if not path.is_file():
            raise FileNotFoundError(f"input file not found: {path.name}")
        return path

    async def promote(self, name: str, verify: Literal["sha256", "ffprobe"] = "sha256",
                      clip_id: Optional[str] = None) -> ArtifactInfo:
        """Off-loop :meth:`ArtifactManager.promote` (hashing and probing large files blocks)."""
        return await asyncio.to_thread(self.artifacts.promote, name, verify, clip_id)

    def progress(self, pct: int, message: str) -> None:
        """Emit step progress to the database and outbox."""
        self._on_progress(pct, message)

    async def run_subprocess(
        self,
        argv: List[str],
        timeout: Optional[float] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> "subprocess.CompletedProcess[str]":
        """Run an external process: no shell, scrubbed environment, killed on timeout or cancellation."""
        return await run_process(argv, timeout=timeout or self.step_timeout_s, cwd=self.workdir,
                                 cancelled=self.cancelled, env=env)


@runtime_checkable
class Backend(Protocol):
    """Protocol implemented by every compute or rendering plugin."""
    name: str

    def probe(self) -> ProbeResult:
        """Detect capabilities and hardware health."""
        ...

    def input_model(self, capability: str) -> Type[BaseModel]:
        """Return the Pydantic schema for this capability."""
        ...

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        """Execute one unit of work."""
        ...
