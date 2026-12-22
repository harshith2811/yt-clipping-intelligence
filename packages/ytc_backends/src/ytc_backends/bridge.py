"""Bridge to the legacy ``yt_clipping`` package, run in its own process.

Only capabilities that really work are advertised. ``bridge.heatmap`` runs the legacy
audience-retention analysis and returns its peaks.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from typing import Type

from pydantic import BaseModel, Field

from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_protocol.job_spec import StepSpec

_WORKER = """
import dataclasses, json, sys
from yt_clipping.discovery.heatmap import HeatmapAnalyzer
hm = HeatmapAnalyzer(cache_dir=sys.argv[2]).extract_heatmap(sys.argv[1])
json.dump({"source": hm.source, "points": len(hm.points),
           "peaks": [dataclasses.asdict(p) for p in hm.peaks]}, open(sys.argv[3], "w", encoding="utf-8"), default=str)
"""


class HeatmapInputs(BaseModel):
    video_id: str = Field(pattern=r"^[A-Za-z0-9_-]{11}$")


class BridgeBackend(Backend):
    """Adapter exposing legacy analysis as a JobSpec capability."""

    def __init__(self, name: str = "bridge") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return HeatmapInputs

    def probe(self) -> ProbeResult:
        # find_spec on the top-level package does not import (and so does not load) the legacy stack.
        if importlib.util.find_spec("yt_clipping") is None:
            return ProbeResult(self.name, False, [], {"reason": "yt_clipping is not installed"})
        return ProbeResult(self.name, True, ["bridge.heatmap"])

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        if step.capability != "bridge.heatmap":
            return StepResult(step.id, "failed", error=f"Unsupported capability: {step.capability}", retryable=False)
        inputs = HeatmapInputs.model_validate(step.inputs)
        part = ctx.artifacts.open_part("heatmap.json")
        try:
            await ctx.run_subprocess([sys.executable, "-c", _WORKER, inputs.video_id,
                                      str(ctx.workdir / "heatmap_cache"), str(part)])
        except subprocess.CalledProcessError as exc:
            detail = re.sub(r"\s+", " ", (exc.stderr or "").strip())[-300:]
            return StepResult(step.id, "failed", error=f"legacy heatmap analysis failed: {detail}")
        info = await ctx.promote("heatmap.json")
        data = json.loads(info.path.read_text(encoding="utf-8"))
        return StepResult(step.id, "completed", {"heatmap_json": str(info.path), **data})
