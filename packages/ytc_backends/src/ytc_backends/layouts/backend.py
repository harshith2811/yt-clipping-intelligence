"""Layouts Backend for Video Compositions."""

from __future__ import annotations

import logging
from typing import Type

from pydantic import BaseModel
from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_protocol.job_spec import StepSpec
from .composer import (
    build_reaction_pip_filter,
    build_split_screen_interview_filter,
    build_talking_head_filter,
)

logger = logging.getLogger("ytc.backends.layouts")


class LayoutsBackend(Backend):
    """Generates composition filtergraphs for interview, talking head, and reaction layouts."""

    def __init__(self, name: str = "layouts") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        return ProbeResult(
            name=self.name,
            available=True,
            capabilities=["layout.interview", "layout.talking_head", "layout.reaction"],
            details={"compositions": ["interview", "talking_head", "reaction"]},
        )

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        cap = step.capability
        inputs = step.inputs
        out_w = inputs.get("out_w", 1080)
        out_h = inputs.get("out_h", 1920)

        if cap == "layout.interview":
            top_x = inputs.get("top_crop_x", 0)
            bot_x = inputs.get("bottom_crop_x", 960)
            src_w = inputs.get("src_w", 1920)
            src_h = inputs.get("src_h", 1080)
            fg = build_split_screen_interview_filter(
                top_crop_x=int(top_x),
                bottom_crop_x=int(bot_x),
                src_w=int(src_w),
                src_h=int(src_h),
                out_w=int(out_w),
                out_h=int(out_h),
            )
            return StepResult(step_id=step.id, status="completed", outputs={"filter_complex": fg, "layout_type": "split_interview"})

        elif cap == "layout.talking_head":
            crop_w = inputs.get("crop_w", 607)
            crop_h = inputs.get("crop_h", 1080)
            crop_x = inputs.get("crop_x", 656)
            crop_y = inputs.get("crop_y", 0)
            vf = build_talking_head_filter(
                crop_w=int(crop_w),
                crop_h=int(crop_h),
                crop_x=int(crop_x),
                crop_y=int(crop_y),
                out_w=int(out_w),
                out_h=int(out_h),
            )
            return StepResult(step_id=step.id, status="completed", outputs={"crop_filter": vf, "layout_type": "talking_head"})

        elif cap == "layout.reaction":
            pip_w = inputs.get("pip_w", 360)
            pip_h = inputs.get("pip_h", 640)
            margin = inputs.get("margin", 40)
            fg = build_reaction_pip_filter(
                pip_w=int(pip_w),
                pip_h=int(pip_h),
                margin=int(margin),
                out_w=int(out_w),
                out_h=int(out_h),
            )
            return StepResult(step_id=step.id, status="completed", outputs={"filter_complex": fg, "layout_type": "reaction_pip"})

        return StepResult(step_id=step.id, status="failed", error=f"Unsupported layout capability: {cap}")
