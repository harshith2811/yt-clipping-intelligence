"""Whisper Backend for ytc-edge."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import shutil
import subprocess
import sys
from typing import Optional, Type

from pydantic import BaseModel
from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_edge.files import validate_safe_name
from ytc_protocol.job_spec import StepSpec

logger = logging.getLogger("ytc.backends.whisper")

#: Desktop compositors fluctuate by this much without any leak.
VRAM_TOLERANCE_MB = 200


class WhisperBackend(Backend):
    """Subprocess Faster-Whisper ASR Backend."""

    def __init__(self, name: str = "whisper") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        # find_spec does not import: the daemon itself must never load CTranslate2 or touch CUDA.
        if importlib.util.find_spec("faster_whisper") is None:
            return ProbeResult(self.name, False, [], {"reason": "faster-whisper is not installed"})
        has_cuda = False
        try:
            probe = subprocess.run(
                [sys.executable, "-c", "import ctranslate2,sys;sys.exit(0 if ctranslate2.get_cuda_device_count()>0 else 1)"],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
            has_cuda = probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass

        caps = ["asr.whisper.cpu"]
        if has_cuda:
            caps.append("asr.whisper.cuda")

        return ProbeResult(
            name=self.name,
            available=True,
            capabilities=caps,
            details={"cuda": has_cuda},
        )

    async def _vram_used_mb(self, ctx: StepContext) -> Optional[int]:
        """Memory in use across GPUs, or ``None`` when nvidia-smi is not available."""
        if not shutil.which("nvidia-smi"):
            return None
        try:
            out = await ctx.run_subprocess(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"], timeout=15.0)
            return sum(int(line) for line in out.stdout.split() if line.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    async def _wait_for_vram(self, ctx: StepContext, baseline: int) -> Optional[str]:
        """Invariant 8: the child has exited; prove its memory came back before NVENC starts."""
        used = baseline
        for _ in range(20):
            current = await self._vram_used_mb(ctx)
            if current is None:
                return "could not verify that GPU memory was released"
            used = current
            if used <= baseline + VRAM_TOLERANCE_MB:
                logger.info("GPU memory back to baseline after ASR: %d MB (baseline %d MB)", used, baseline)
                return None
            await asyncio.sleep(0.5)
        return f"GPU memory did not return to baseline after ASR ({used} MB used, baseline {baseline} MB)"

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = step.inputs
        audio = ctx.resolve_input(inputs.get("audio_path") or inputs.get("video_path") or inputs.get("source_path"))
        out_name = validate_safe_name(inputs.get("output_json", "transcript.json"))
        out_part = ctx.artifacts.open_part(out_name)
        model_size = str(inputs.get("model_size", "base"))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", model_size):
            raise ValueError("invalid model_size")

        device = "cuda" if step.capability == "asr.whisper.cuda" else "cpu"
        baseline = await self._vram_used_mb(ctx) if device == "cuda" else None
        ctx.progress(10, f"Spawning isolated Whisper worker on {device} ({model_size})")
        try:
            await ctx.run_subprocess([
                sys.executable, "-m", "ytc_backends.whisper.worker", "--audio", str(audio), "--output", str(out_part),
                "--device", device, "--model-size", model_size,
            ])
        except subprocess.TimeoutExpired:
            return StepResult(step.id, "failed", error="transcription exceeded the step deadline", error_code="STEP_TIMEOUT")
        except subprocess.CalledProcessError as exc:
            return StepResult(step.id, "failed", error=f"Whisper worker failed: {(exc.stderr or '').strip()[-400:]}")
        if baseline is not None:
            problem = await self._wait_for_vram(ctx, baseline)
            if problem:
                return StepResult(step.id, "failed", error=problem, error_code="VRAM_NOT_RELEASED")

        info = await ctx.promote(out_name)
        ctx.progress(100, f"Transcription completed: {out_name}")

        try:
            transcript_data = json.loads(info.path.read_text(encoding="utf-8"))
            return StepResult(
                step_id=step.id,
                status="completed",
                outputs={
                    "transcript_path": str(info.path),
                    "segments": transcript_data.get("segments", []),
                    "language": transcript_data.get("language", "en"),
                },
            )
        except Exception as exc:
            return StepResult(step_id=step.id, status="failed", error=f"Failed to read transcript output: {exc}")
