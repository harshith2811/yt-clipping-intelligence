"""
Local Compute Provider.
Executes rendering workloads locally on-host using native FFmpeg and local media tools.
Zero external infrastructure required for standard local developer execution.
"""

from __future__ import annotations
import copy
import os
import time
import shutil
import subprocess
import logging
from dataclasses import fields
from typing import List, Dict, Any, Optional

from .base import RenderResult, HealthStatus
from ..job_plan import JobPlan
from ...contracts.models import (
    HighlightCandidate,
    RenderProfile,
    Transcript,
    TranscriptSegment,
    WordTimestamp,
    ScoreBreakdown,
)
from ...rendering.renderer import FFmpegRenderer

logger = logging.getLogger(__name__)


def plan_candidate(plan: JobPlan) -> HighlightCandidate:
    """The candidate the plan was built from, or the closest equivalent for a hand-written plan."""
    if plan.intelligence.candidate:
        return HighlightCandidate.from_dict(copy.deepcopy(plan.intelligence.candidate))
    return HighlightCandidate(
        candidate_id=plan.intelligence.candidate_id,
        video_id=plan.video_id,
        start_seconds=plan.source.clip_start,
        end_seconds=plan.source.clip_end,
        duration_seconds=plan.source.clip_duration,
        score=plan.intelligence.score,
        breakdown=ScoreBreakdown(),
        hook_title=plan.intelligence.hook_title or "",
        suggested_description=plan.intelligence.suggested_description or "",
        rationale=plan.intelligence.rationale,
    )


def _plan_profile(plan: JobPlan) -> RenderProfile:
    if plan.output.render_profile:
        # A plan written by a newer 1.x build may carry settings this renderer does not have.
        known = {f.name for f in fields(RenderProfile)}
        return RenderProfile.from_dict({k: v for k, v in plan.output.render_profile.items() if k in known})

    cta = plan.visual.cta_instructions or {}
    outro = plan.visual.outro_instructions or {}
    return RenderProfile(
        width=plan.visual.target_width,
        height=plan.visual.target_height,
        aspect_ratio=plan.visual.aspect_ratio,
        fps=plan.output.fps,
        crf=plan.output.crf,
        vcodec=plan.output.vcodec,
        acodec=plan.output.acodec,
        burn_subtitles=plan.presentation.subtitles_enabled,
        layout_mode=plan.visual.layout_mode,
        subtitle_preset=plan.presentation.subtitle_preset,
        enable_cta=bool(cta.get("enabled", False)),
        cta_text=cta.get("text", "Subscribe for more"),
        cta_timing=cta.get("timing", "end"),
        cta_style=cta.get("style", "modern_pill"),
        cta_margin_bottom=int(cta.get("margin_bottom", 440)),
        enable_outro_card=bool(outro.get("enabled", False)),
        outro_duration=float(outro.get("duration", 2.5)),
        outro_channel_name=outro.get("channel_name"),
    )


def _word(w: Dict[str, Any]) -> WordTimestamp:
    return WordTimestamp(
        word=w["word"],
        start=float(w["start"]),
        end=float(w["end"]),
        confidence=float(w.get("confidence", 1.0)),
        speaker_tag=w.get("speaker_tag"),
    )


def plan_words(plan: JobPlan) -> List[WordTimestamp]:
    return [_word(w) for w in plan.presentation.words]


def _plan_transcript(plan: JobPlan) -> Optional[Transcript]:
    info = plan.presentation.transcript_info
    if not info and not plan.intelligence.transcript_segments:
        return None
    words = plan_words(plan)
    segments = []
    for idx, s in enumerate(plan.intelligence.transcript_segments):
        start, end = float(s.get("start", 0.0)), float(s.get("end", 0.0))
        # Hand-written plans may list words only once, at plan level.
        seg_words = [_word(w) for w in s["words"]] if "words" in s else [w for w in words if start <= w.start < end]
        segments.append(
            TranscriptSegment(
                segment_id=s.get("segment_id", idx + 1),
                start=start,
                end=end,
                text=s.get("text", ""),
                words=seg_words,
                speaker_tag=s.get("speaker_tag"),
            )
        )
    return Transcript(
        video_id=plan.video_id,
        language=info.get("language", "en"),
        duration_seconds=plan.source.source_duration,
        text=" ".join(s.text for s in segments),
        segments=segments,
        provider=info.get("provider", ""),
        model_version=info.get("model_version", ""),
    )


class LocalComputeProvider:
    """
    Local in-process compute provider using native FFmpeg.
    Default execution backend for zero-friction local development.
    """

    def __init__(self, renderer: Optional[FFmpegRenderer] = None):
        self.renderer = renderer or FFmpegRenderer()
        self.provider_name = "local"

    def get_capabilities(self) -> List[str]:
        capabilities = [
            "ffmpeg",
            "local_execution",
            "job_plan_v1",
            "subtitles",
            "active_speaker",
            "blur_background",
            "split_screen",
            "cta_overlay",
            "outro_card",
        ]
        # Check if NVIDIA NVENC is supported locally
        try:
            res = subprocess.run(
                ["ffmpeg", "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if "h264_nvenc" in res.stdout:
                capabilities.append("h264_nvenc")
            if "hevc_nvenc" in res.stdout:
                capabilities.append("hevc_nvenc")
        except Exception:
            pass
        return capabilities

    def probe_health(self) -> HealthStatus:
        details: Dict[str, Any] = {}
        ffmpeg_available = False
        ffmpeg_version = "unknown"

        try:
            res = subprocess.run(
                ["ffmpeg", "-version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                ffmpeg_available = True
                first_line = res.stdout.split("\n", 1)[0]
                ffmpeg_version = first_line.strip()
                details["ffmpeg_version"] = ffmpeg_version
        except Exception as exc:
            details["ffmpeg_error"] = str(exc)

        # Storage capacity check
        free_bytes = 0
        try:
            total, used, free = shutil.disk_usage(".")
            free_bytes = free
            details["free_disk_gb"] = round(free / (1024**3), 2)
        except Exception:
            pass

        available = ffmpeg_available and (free_bytes > 500 * 1024 * 1024)  # At least 500MB
        status = "HEALTHY" if available else ("DEGRADED" if ffmpeg_available else "UNHEALTHY")

        return HealthStatus(
            status=status,
            provider=self.provider_name,
            available=available,
            capabilities=self.get_capabilities(),
            details=details,
        )

    def execute_render(self, plan: JobPlan) -> RenderResult:
        """
        Consumes an immutable JobPlan and renders the target clip using FFmpeg.
        """
        start_time = time.perf_counter()
        os.makedirs(plan.output.output_dir, exist_ok=True)

        try:
            candidate = plan_candidate(plan)
            profile = _plan_profile(plan)
            transcript = _plan_transcript(plan)

            # Execute rendering using existing robust FFmpegRenderer
            rendered = self.renderer.render_clip(
                source_path=plan.source.source_path,
                candidate=candidate,
                profile=profile,
                output_dir=plan.output.output_dir,
                transcript=transcript,
            )

            duration = rendered.duration_seconds
            file_hash = rendered.file_hash
            actual_path = rendered.file_path

            file_size = getattr(rendered, "file_size_bytes", 0)
            if not file_size and os.path.exists(actual_path):
                try:
                    file_size = os.path.getsize(actual_path)
                except OSError:
                    file_size = 0

            elapsed = round(time.perf_counter() - start_time, 3)

            return RenderResult(
                success=True,
                output_path=actual_path,
                clip_id=rendered.clip_id,
                duration_seconds=duration,
                file_hash=file_hash,
                file_size_bytes=file_size,
                provider_name=self.provider_name,
                execution_time_seconds=elapsed,
                telemetry={
                    "plan_id": plan.plan_id,
                    "job_id": getattr(rendered, "job_id", ""),
                    "candidate_id": getattr(rendered, "candidate_id", rendered.clip_id),
                    "manifest_path": getattr(rendered, "manifest_path", ""),
                    "rendered_at": getattr(rendered, "rendered_at", ""),
                    "width": getattr(rendered, "width", plan.visual.target_width),
                    "height": getattr(rendered, "height", plan.visual.target_height),
                    "vcodec": plan.output.vcodec,
                    "layout_mode": plan.visual.layout_mode,
                },
            )

        except Exception as exc:
            elapsed = round(time.perf_counter() - start_time, 3)
            logger.error(f"[LocalComputeProvider] Render execution failed: {exc}")
            return RenderResult(
                success=False,
                output_path="",
                clip_id=plan.intelligence.candidate_id,
                duration_seconds=0.0,
                file_hash="",
                file_size_bytes=0,
                provider_name=self.provider_name,
                execution_time_seconds=elapsed,
                error_message=str(exc),
                telemetry={"plan_id": plan.plan_id},
            )
