"""
Base ComputeProvider Interface and Execution Contracts.
Establishes an interchangeable, provider-agnostic execution layer for video rendering.
"""

from __future__ import annotations
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Any, Optional, Protocol, runtime_checkable
from datetime import datetime, timezone

from ..job_plan import JobPlan
from ...contracts.models import RenderedClip


@dataclass
class RenderResult:
    """Standardized result returned by any ComputeProvider following job execution."""
    success: bool
    output_path: str
    clip_id: str
    duration_seconds: float
    file_hash: str
    file_size_bytes: int
    provider_name: str
    execution_time_seconds: float = 0.0
    error_message: Optional[str] = None
    telemetry: Dict[str, Any] = field(default_factory=dict)
    completed_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_rendered_clip(self) -> RenderedClip:
        """Converts RenderResult to legacy RenderedClip for full pipeline compatibility."""
        return RenderedClip(
            clip_id=self.clip_id,
            job_id=self.telemetry.get("job_id", f"job-{self.clip_id}"),
            candidate_id=self.telemetry.get("candidate_id") or self.clip_id,
            file_path=self.output_path,
            file_hash=self.file_hash,
            duration_seconds=self.duration_seconds,
            width=self.telemetry.get("width", 1080),
            height=self.telemetry.get("height", 1920),
            manifest_path=self.telemetry.get("manifest_path", ""),
            rendered_at=self.telemetry.get("rendered_at") or self.completed_at,
        )


@dataclass
class HealthStatus:
    """Health, readiness, and capability report of a ComputeProvider."""
    status: str  # "HEALTHY", "DEGRADED", "UNHEALTHY", "UNCONFIGURED"
    provider: str
    available: bool
    capabilities: List[str]
    details: Dict[str, Any] = field(default_factory=dict)
    checked_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@runtime_checkable
class ComputeProvider(Protocol):
    """
    Protocol defining the execution contract for video compute providers.
    Allows local in-process, remote API, and queue-based backends to be swapped
    without modifying content intelligence or orchestration logic.
    """

    def execute_render(self, plan: JobPlan) -> RenderResult:
        """Executes rendering specified by the immutable JobPlan."""
        ...

    def get_capabilities(self) -> List[str]:
        """Returns the list of hardware/software capabilities provided by this backend."""
        ...

    def probe_health(self) -> HealthStatus:
        """Inspects provider readiness and runtime health."""
        ...
