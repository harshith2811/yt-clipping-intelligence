"""Captions Backend for ASS Subtitle Generation."""

from __future__ import annotations

import json
import logging
from typing import Type

from pydantic import BaseModel
from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_protocol.job_spec import StepSpec
from .ass import build_ass_karaoke_script

logger = logging.getLogger("ytc.backends.captions")


class CaptionsBackend(Backend):
    """Generates ASS karaoke captions from transcription word timings."""

    def __init__(self, name: str = "captions") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        return ProbeResult(
            name=self.name,
            available=True,
            capabilities=["captions.ass.karaoke"],
            details={"karaoke": True},
        )

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = step.inputs
        segments = inputs.get("segments", [])

        transcript_path = inputs.get("transcript_path")
        if transcript_path and not segments:
            segments = json.loads(ctx.resolve_input(transcript_path).read_text(encoding="utf-8")).get("segments", [])

        if not segments:
            return StepResult(step_id=step.id, status="failed", error="No transcript segments provided for caption generation")

        video_width = inputs.get("video_width", 1080)
        video_height = inputs.get("video_height", 1920)
        font_name = inputs.get("font_name", "Arial")
        font_size = inputs.get("font_size", 48)

        ass_script = build_ass_karaoke_script(
            segments=segments,
            video_width=int(video_width),
            video_height=int(video_height),
            font_name=str(font_name),
            font_size=int(font_size),
        )

        out_name = inputs.get("output_ass", "captions.ass")
        out_part = ctx.artifacts.open_part(out_name)
        out_part.write_text(ass_script, encoding="utf-8")
        info = await ctx.promote(out_name)

        return StepResult(
            step_id=step.id,
            status="completed",
            outputs={
                "ass_path": str(info.path),
                "line_count": len(ass_script.splitlines()),
            },
        )
