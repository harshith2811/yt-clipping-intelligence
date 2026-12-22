"""Media inspection. Failure is always fatal; nothing here invents a dimension or duration."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Optional


class MediaError(ValueError):
    """The file is not readable media, or lacks a required stream."""


@dataclass(frozen=True)
class MediaInfo:
    duration_s: float
    width: int
    height: int
    has_video: bool
    has_audio: bool
    codec: Optional[str]
    fps: Optional[float]


def _run(argv: list[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError(f"media inspection failed: {type(exc).__name__}") from exc


def _fps(raw: Optional[str]) -> Optional[float]:
    try:
        return float(Fraction(raw)) if raw else None
    except (ValueError, ZeroDivisionError):
        return None


def _probe_ffprobe(binary: str, path: Path) -> MediaInfo:
    proc = _run([binary, "-v", "error", "-show_entries",
                 "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate:stream_disposition=attached_pic",
                 "-of", "json", str(path)], 30)
    if proc.returncode != 0:
        raise MediaError(f"not readable media: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout)
        duration = float(data.get("format", {}).get("duration") or 0.0)
    except (ValueError, TypeError) as exc:
        raise MediaError("ffprobe returned unexpected output") from exc
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    return MediaInfo(
        duration_s=duration,
        width=int((video or {}).get("width") or 0),
        height=int((video or {}).get("height") or 0),
        has_video=video is not None,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        codec=(video or {}).get("codec_name"),
        fps=_fps((video or {}).get("avg_frame_rate")),
    )


def _probe_ffmpeg(binary: str, path: Path) -> MediaInfo:
    """Fallback for installations that ship ffmpeg without ffprobe."""
    text = _run([binary, "-hide_banner", "-i", str(path)], 30).stderr
    duration = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    video = next((line for line in text.splitlines()
                  if re.search(r"Stream #0:\d+.*: Video:", line) and "attached pic" not in line), None)
    audio = re.search(r"Stream #0:\d+.*: Audio:", text)
    if video is None and audio is None:
        raise MediaError("no audio or video stream found")
    size = re.search(r",\s*(\d{2,5})x(\d{2,5})[,\s]", video or "")
    codec = re.search(r"Video:\s*([A-Za-z0-9_]+)", video or "")
    fps = re.search(r"([\d.]+)\s*fps", video or "")
    h, m, s = duration.groups() if duration else ("0", "0", "0")
    return MediaInfo(
        duration_s=int(h) * 3600 + int(m) * 60 + float(s),
        width=int(size.group(1)) if size else 0,
        height=int(size.group(2)) if size else 0,
        has_video=video is not None,
        has_audio=audio is not None,
        codec=codec.group(1) if codec else None,
        fps=float(fps.group(1)) if fps else None,
    )


def probe_media(path: Path) -> MediaInfo:
    ffprobe, ffmpeg = shutil.which("ffprobe"), shutil.which("ffmpeg")
    if ffprobe:
        info = _probe_ffprobe(ffprobe, path)
    elif ffmpeg:
        info = _probe_ffmpeg(ffmpeg, path)
    else:
        raise MediaError("ffprobe or ffmpeg is required for media verification but neither is on PATH")
    if not (info.has_video or info.has_audio):
        raise MediaError("no audio or video stream found")
    return info


def verify_video(path: Path) -> MediaInfo:
    """Require a real, decodable video stream with known dimensions and duration."""
    info = probe_media(path)
    if not info.has_video or info.width <= 0 or info.height <= 0:
        raise MediaError("no video stream with valid dimensions")
    if info.duration_s <= 0:
        raise MediaError("video duration is zero or unknown")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        # Container headers can look fine while the payload is garbage: decode the first second.
        proc = _run([ffmpeg, "-v", "error", "-xerror", "-t", "1", "-i", str(path), "-map", "0:v:0", "-f", "null", "-"], 60)
        if proc.returncode != 0:
            raise MediaError(f"video does not decode: {proc.stderr.strip()[:200]}")
    return info
