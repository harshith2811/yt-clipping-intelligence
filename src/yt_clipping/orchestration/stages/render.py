"""
Render Stage.
Consumes an immutable JobPlan and delegates execution to the configured ComputeProvider.
Maintains absolute decoupling between content decisions and compute backends.
"""

from __future__ import annotations
import hashlib
import os
import logging
from typing import Optional

from ..job_plan import JobPlan
from ..compute import ComputeProvider, RenderResult, get_compute_provider
from ..compute.local import plan_candidate, plan_words
from ...rendering.b_roll import BRollOverlayEngine

logger = logging.getLogger(__name__)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_output(result: RenderResult) -> Optional[str]:
    """A provider's word is not proof: the file must be here and match its hash."""
    if not result.output_path or not os.path.isfile(result.output_path):
        return f"its output file is not available here: '{result.output_path}'"
    if os.path.getsize(result.output_path) == 0:
        return f"its output file is empty: '{result.output_path}'"
    if not result.file_hash:
        return "it did not report a SHA-256 for the output"
    if _sha256(result.output_path) != result.file_hash.lower():
        return f"the output does not match the reported SHA-256: '{result.output_path}'"
    return None


class RenderStage:
    """
    Executes rendering and video assembly via a pluggable ComputeProvider.
    Never hardcodes FFmpeg subprocesses into pipeline orchestration.
    """

    def __init__(
        self,
        compute_provider: Optional[ComputeProvider] = None,
        b_roll_engine: Optional[BRollOverlayEngine] = None,
        output_dir: str = "data/rendered_clips",
    ):
        self.compute_provider = compute_provider or get_compute_provider("local")
        self.b_roll_engine = b_roll_engine or BRollOverlayEngine()
        self.output_dir = output_dir

    def execute(
        self,
        plan: JobPlan,
        enable_broll: bool = False,
        broll_assets_dir: Optional[str] = None,
    ) -> RenderResult:
        """
        Executes rendering by dispatching the JobPlan to the active ComputeProvider.
        """
        result = self.compute_provider.execute_render(plan)

        if result.success:
            problem = _verify_output(result)
            if problem:
                result.success = False
                result.error_message = f"{result.provider_name} provider reported success but {problem}"

        if not result.success:
            logger.error(f"[RenderStage] Primary render failed: {result.error_message}")
            return result

        # Post-render B-Roll overlay if requested and enabled
        if enable_broll and self.b_roll_engine:
            try:
                broll_out_path = os.path.join(
                    self.output_dir,
                    f"{os.path.splitext(os.path.basename(result.output_path))[0]}_broll.mp4",
                )
                broll_res = self.b_roll_engine.apply_broll_overlay(
                    video_path=result.output_path,
                    output_path=broll_out_path,
                    words=plan_words(plan),
                    candidate=plan_candidate(plan),
                    clip_start=plan.source.clip_start,
                    clip_end=plan.source.clip_end,
                    assets_dir=broll_assets_dir,
                )
                result.telemetry["broll_overlay"] = broll_res.to_dict()
                if broll_res.applied and os.path.exists(broll_res.output_video_path):
                    prev_path = result.output_path
                    result.output_path = broll_res.output_video_path
                    result.file_hash = broll_res.file_hash or _sha256(result.output_path)
                    result.file_size_bytes = os.path.getsize(result.output_path)
                    if prev_path != result.output_path and os.path.exists(prev_path):
                        try:
                            os.remove(prev_path)
                        except OSError:
                            pass
            except Exception as broll_err:
                # The clip itself is good; keep it, and leave a trace that the overlay is missing.
                logger.warning(f"[RenderStage] B-roll overlay failed, keeping the plain render: {broll_err}")
                result.telemetry["broll_overlay"] = {"applied": False, "error": str(broll_err)}

        return result
