"""Job specification contracts (Architecture V3.1, Protocol Version 1).

Allows pluggable execution graphs (DAGs) on edge workers, enabling any compute backend
and any rendering engine to execute tasks described in a uniform, backend-agnostic schema.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, model_validator

CAPABILITY_PATTERN = r"^[a-z0-9]+(\.[a-z0-9_]+){1,5}$"
_CAP_RE = re.compile(CAPABILITY_PATTERN)


class _JobContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class SourceSpec(_JobContract):
    """Specification of the input media source."""
    kind: Literal["url", "local_ref"]
    uri: str = Field(min_length=1, max_length=2048)


class OutputSpec(_JobContract):
    """Specification of desired job outputs."""
    clip_naming_base: str = Field(default="{video_id}", min_length=1, max_length=64)
    aspects: List[str] = Field(default_factory=lambda: ["9:16"])
    preview_policy: str = Field(default="proxy720p")


class StepSpec(_JobContract):
    """One discrete unit of work in a JobSpec DAG."""
    id: str = Field(pattern=r"^[a-z0-9_-]{1,32}$")
    capability: str = Field(pattern=CAPABILITY_PATTERN)
    backend: Optional[str] = Field(default=None, pattern=r"^[a-z0-9_-]{1,32}$")
    inputs: Dict[str, Any] = Field(default_factory=dict)
    depends_on: List[str] = Field(default_factory=list)
    timeout_s: int = Field(default=300, ge=1, le=86400)
    gpu_exclusive: bool = False


class JobSpec(_JobContract):
    """Declarative DAG of compute/rendering steps."""
    spec_version: Literal[1] = 1
    #: Optional: publish/reconcile jobs operate on artifacts already on the edge.
    source: Optional[SourceSpec] = None
    steps: List[StepSpec] = Field(min_length=1, max_length=32)
    outputs: OutputSpec = Field(default_factory=OutputSpec)

    @model_validator(mode="after")
    def validate_dag(self) -> "JobSpec":
        step_ids: set[str] = set()
        for s in self.steps:
            if s.id in step_ids:
                raise ValueError(f"Duplicate step id: {s.id}")
            step_ids.add(s.id)

        graph: Dict[str, List[str]] = {}
        for s in self.steps:
            for dep in s.depends_on:
                if dep not in step_ids:
                    raise ValueError(f"Step '{s.id}' depends on unknown step '{dep}'")
                if dep == s.id:
                    raise ValueError(f"Step '{s.id}' cannot depend on itself")
            graph[s.id] = list(s.depends_on)

        # Topological cycle detection (0: unvisited, 1: visiting, 2: visited)
        visited: Dict[str, int] = {}

        def dfs(node: str, path: List[str]) -> None:
            visited[node] = 1
            for neighbor in graph.get(node, []):
                state = visited.get(neighbor, 0)
                if state == 1:
                    cycle = " -> ".join(path + [neighbor])
                    raise ValueError(f"Cycle detected in JobSpec DAG: {cycle}")
                if state == 0:
                    dfs(neighbor, path + [neighbor])
            visited[node] = 2

        for s in self.steps:
            if visited.get(s.id, 0) == 0:
                dfs(s.id, [s.id])

        return self


# ---------------------------------------------------------------------------
# Typed capability inputs
# ---------------------------------------------------------------------------

class RenderH264Inputs(_JobContract):
    input_ref: str
    aspect: str = "9:16"
    crf: int = Field(default=25, ge=0, le=51)
    preset: str = Field(default="fast", max_length=32)
    encoder: Optional[str] = Field(default=None, max_length=32)


class WhisperInputs(_JobContract):
    audio_ref: str
    model_size: str = Field(default="base", max_length=32)
    device: str = Field(default="auto", max_length=16)
    compute_type: str = Field(default="auto", max_length=16)


class VisionInputs(_JobContract):
    video_ref: str
    detector: str = Field(default="yunet", max_length=32)
    max_width: int = Field(default=960, ge=64, le=7680)


class CaptionsInputs(_JobContract):
    transcript_ref: str
    font_name: str = Field(default="Arial", max_length=64)
    font_size: int = Field(default=48, ge=8, le=256)
    karaoke: bool = True


class LayoutsInputs(_JobContract):
    video_ref: str
    layout_type: str = Field(default="talking_head", max_length=32)
    options: Dict[str, Any] = Field(default_factory=dict)


class CommandInputs(_JobContract):
    """Inputs for a locally configured command backend.

    There is deliberately no ``argv``: the command line is defined only in the
    workstation's own ``backends.toml``. A job may supply declared parameters.
    """

    input_ref: Optional[str] = None
    params: Dict[str, Union[str, int, float, bool]] = Field(default_factory=dict)


class HttpInputs(_JobContract):
    """Inputs for a locally configured HTTP backend (URL and auth live on the workstation)."""

    payload: Dict[str, Any] = Field(default_factory=dict)
