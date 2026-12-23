"""FFmpeg and Hardware Video Rendering Backend (Architecture V3.1, §5.4)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Type

from pydantic import BaseModel

from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_edge.files import validate_safe_name
from ytc_edge.media import probe_media
from ytc_protocol.job_spec import StepSpec
from ytc_protocol.worker_protocol import PREVIEW_VIDEO_MAX_BYTES

logger = logging.getLogger("ytc.backends.ffmpeg")

_ENCODERS = {
    "render.h264.nvenc": "h264_nvenc",
    "render.h264.qsv": "h264_qsv",
    "render.h264.amf": "h264_amf",
    "render.h264.videotoolbox": "h264_videotoolbox",
    "render.h264.libx264": "libx264",
}
_QUALITY = {
    "h264_nvenc": ["-preset", "p4", "-cq", "23", "-b:v", "0"],
    "h264_qsv": ["-global_quality", "23"],
    "h264_amf": ["-rc", "cqp", "-qp_i", "22", "-qp_p", "24"],
    "h264_videotoolbox": ["-b:v", "8M"],
    "libx264": ["-preset", "fast", "-crf", "21"],
}

#: Filters a job may use. None of these can read files, open devices or touch the network.
_ALLOWED_FILTERS = frozenset({
    "crop", "scale", "pad", "split", "asplit", "vstack", "hstack", "overlay", "setsar", "setdar", "format", "fps",
    "setpts", "asetpts", "trim", "atrim", "boxblur", "gblur", "zoompan", "fade", "afade", "eq", "volume", "null", "anull",
})
_FILTER_RE = re.compile(r"^(?:\s*\[[A-Za-z0-9_:]+\])*\s*([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:=|\s*(?:\[|$))")


def escape_ffmpeg_filter_path(path: Path | str) -> str:
    """Escape file path for FFmpeg subtitles/ass filter across Windows and POSIX."""
    text = str(Path(path).resolve()).replace("\\", "/")
    text = re.sub(r"^([a-zA-Z]):", r"\1\\:", text)
    return text.replace("'", r"'\\\''")


def _split_filters(graph: str) -> List[str]:
    """Split a filtergraph on ``,`` and ``;`` outside quotes."""
    parts, current, quoted = [], "", False
    for ch in graph:
        if ch == "'":
            quoted = not quoted
        if ch in ",;" and not quoted:
            parts.append(current)
            current = ""
        else:
            current += ch
    if quoted:
        raise ValueError("unbalanced quote in filter")
    return [*parts, current]


def validate_filtergraph(graph: Any) -> str:
    """Allow only known-safe filters; everything else (movie, sendcmd, ass, drawtext...) is refused."""
    if not isinstance(graph, str) or not graph or len(graph) > 20_000 or "\\" in graph or "\n" in graph:
        raise ValueError("invalid filter")
    for part in _split_filters(graph):
        match = _FILTER_RE.match(part)
        if not match or match.group(1) not in _ALLOWED_FILTERS:
            raise ValueError(f"filter not allowed: {part.strip()[:40]!r}")
    return graph


def _seconds(inputs: Dict[str, Any], key: str) -> Optional[float]:
    value = inputs.get(key)
    if value is None:
        return None
    number = float(value)
    if not 0 <= number <= 24 * 3600:
        raise ValueError(f"{key} is out of range")
    return number


class FFmpegBackend(Backend):
    """FFmpeg media processing and hardware rendering backend."""

    def __init__(self, name: str = "ffmpeg_system") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        """Detect encoders by really encoding; NVENC rejects very small frames, hence 320x240."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return ProbeResult(self.name, False, [], {"reason": "ffmpeg not found on system PATH"})
        candidates = ["render.h264.libx264", "render.h264.nvenc", "render.h264.qsv", "render.h264.amf"]
        if sys.platform == "darwin":
            candidates.append("render.h264.videotoolbox")
        caps = ["media.probe", "media.proxy720"]
        for capability in candidates:
            cmd = [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc=d=0.2:s=320x240:r=30", "-pix_fmt", "yuv420p",
                   "-c:v", _ENCODERS[capability], "-f", "null", "-"]
            try:
                if subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15).returncode == 0:
                    caps.append(capability)
            except (OSError, subprocess.TimeoutExpired):
                continue
        return ProbeResult(self.name, True, caps)

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        if step.capability == "media.probe":
            return await self._execute_probe(step, ctx)
        if step.capability == "media.proxy720":
            return await self._execute_proxy720(step, ctx)
        if step.capability in _ENCODERS:
            return await self._execute_render(step, ctx)
        return StepResult(step.id, "failed", error=f"Unsupported capability: {step.capability}", retryable=False)

    @staticmethod
    def _source(step: StepSpec, ctx: StepContext) -> Path:
        return ctx.resolve_input(step.inputs.get("source_path") or step.inputs.get("video_path"))

    async def _execute_probe(self, step: StepSpec, ctx: StepContext) -> StepResult:
        info = await asyncio.to_thread(probe_media, self._source(step, ctx))
        data = {"duration_s": info.duration_s, "width": info.width, "height": info.height, "codec": info.codec,
                "fps": info.fps, "has_audio": info.has_audio, "has_video": info.has_video}
        return StepResult(step.id, "completed", {"probe": data, **data})

    async def _run(self, step: StepSpec, ctx: StepContext, cmd: List[str]) -> Optional[StepResult]:
        """Run ffmpeg under the step's own deadline. Returns a failure result, or ``None`` on success."""
        try:
            await ctx.run_subprocess(cmd)
        except subprocess.TimeoutExpired:
            return StepResult(step.id, "failed", error="ffmpeg exceeded the step deadline", error_code="STEP_TIMEOUT")
        except subprocess.CalledProcessError as exc:
            return StepResult(step.id, "failed", error=f"ffmpeg failed: {(exc.stderr or '').strip()[-400:]}")
        return None

    async def _execute_proxy720(self, step: StepSpec, ctx: StepContext) -> StepResult:
        source = self._source(step, ctx)
        proxy = validate_safe_name(step.inputs.get("output_proxy", "proxy.mp4"))
        poster = validate_safe_name(step.inputs.get("output_poster", "poster.webp"))
        ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
        scale = "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2:black"
        part = ctx.artifacts.open_part(proxy)
        ctx.progress(20, "Generating 720p micro-proxy")
        # Raise CRF until the object fits the hard storage cap.
        for crf in (25, 28, 31, 34):
            failure = await self._run(step, ctx, [
                ffmpeg, "-y", "-v", "error", "-i", str(source), "-vf", scale, "-r", "24", "-c:v", "libx264",
                "-preset", "fast", "-crf", str(crf), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "48k", "-ac", "1",
                "-movflags", "+faststart", "-f", "mp4", str(part)])
            if failure:
                return failure
            if part.stat().st_size <= PREVIEW_VIDEO_MAX_BYTES:
                break
        else:
            return StepResult(step.id, "failed", error="proxy cannot be made small enough", error_code="PROXY_TOO_LARGE",
                              retryable=False)
        info = await ctx.promote(proxy, "ffprobe")
        ctx.progress(70, "Extracting WebP poster frame")
        failure = await self._run(step, ctx, [
            ffmpeg, "-y", "-v", "error", "-i", str(info.path), "-frames:v", "1", "-c:v", "libwebp", "-q:v", "75",
            "-f", "webp", str(ctx.artifacts.open_part(poster))])
        if failure:
            return failure
        poster_info = await ctx.promote(poster)
        ctx.progress(100, "Micro-proxy and poster created")
        return StepResult(step.id, "completed", {
            "proxy_path": str(info.path), "poster_path": str(poster_info.path), "proxy_size": info.byte_size,
            "proxy_sha256": info.sha256, "poster_sha256": poster_info.sha256, "duration_s": info.duration_s,
            "width": info.width, "height": info.height})

    async def _execute_render(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = step.inputs
        source = self._source(step, ctx)
        name = validate_safe_name(inputs.get("output_name", f"{ctx.job_id}_c1.mp4"))
        if not name.endswith(".mp4"):
            raise ValueError("output_name must end in .mp4")
        start, duration, end = (_seconds(inputs, k) for k in ("start_s", "duration_s", "end_s"))
        if duration is None and end is not None:
            duration = end - (start or 0.0)
        if duration is not None and duration <= 0:
            raise ValueError("clip duration must be positive")

        cmd: List[str] = [shutil.which("ffmpeg") or "ffmpeg", "-y", "-v", "error"]
        if start is not None:
            cmd += ["-ss", str(start)]
        cmd += ["-i", str(source)]
        if inputs.get("secondary_path"):  # e.g. the picture-in-picture source of layout.reaction
            cmd += ["-i", str(ctx.resolve_input(inputs["secondary_path"]))]

        subtitles = ""
        ass = inputs.get("ass_path") or inputs.get("subtitles_path")
        if ass:
            subtitles = f"ass='{escape_ffmpeg_filter_path(ctx.resolve_input(ass))}'"
        if inputs.get("filter_complex"):
            graph = validate_filtergraph(inputs["filter_complex"])
            if "[outv]" not in graph:
                raise ValueError("filter_complex must produce [outv]")
            final = "[outv]"
            if subtitles:
                graph, final = f"{graph};[outv]{subtitles}[subv]", "[subv]"
            cmd += ["-filter_complex", graph, "-map", final, "-map", "0:a?"]
        else:
            chain = [validate_filtergraph(inputs["crop_filter"])] if inputs.get("crop_filter") else []
            chain += [subtitles] if subtitles else []
            if chain:
                cmd += ["-vf", ",".join(chain)]
        if duration is not None:
            cmd += ["-t", str(duration)]
        part = str(ctx.artifacts.open_part(name))

        def tail(encoder: str) -> List[str]:
            return ["-c:v", encoder, *_QUALITY[encoder], "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", "-f", "mp4", part]

        encoder = _ENCODERS[step.capability]
        ctx.progress(30, f"Rendering clip with {encoder}")
        failure = await self._run(step, ctx, cmd + tail(encoder))
        if failure and encoder != "libx264" and failure.error_code != "STEP_TIMEOUT":
            logger.warning("%s failed, falling back to libx264: %s", encoder, failure.error)
            encoder = "libx264"
            failure = await self._run(step, ctx, cmd + tail(encoder))
        if failure:
            return failure
        info = await ctx.promote(name, "ffprobe", clip_id=Path(name).stem)
        ctx.progress(100, f"Render completed: {name}")
        return StepResult(step.id, "completed", {
            "clip_id": info.clip_id, "artifact_path": str(info.path), "sha256": info.sha256, "encoder": encoder,
            "duration_s": info.duration_s, "width": info.width, "height": info.height})
