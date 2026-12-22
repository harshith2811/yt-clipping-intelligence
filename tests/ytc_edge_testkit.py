"""Helpers for edge tests: locally configured command backends and real sample media."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import pytest

from ytc_edge.backend_api import StepContext
from ytc_edge.backends.command import CommandBackend
from ytc_edge.db import EdgeDatabase
from ytc_edge.executor import JobExecutor
from ytc_edge.router import BackendRouter
from ytc_protocol.job_spec import JobSpec, SourceSpec, StepSpec


def script_backend(directory: Path, name: str, code: str, outputs: Sequence[str] = (), *,
                   argv_tail: Sequence[str] = ("{workdir}",), capability: Optional[str] = None) -> CommandBackend:
    """A command backend exactly as an operator would configure it: fixed program, fixed arguments."""
    script = directory / f"{name}.py"
    script.write_text(code, encoding="utf-8")
    return CommandBackend(name=name, capabilities=[capability or f"exec.command.{name}"],
                          argv_template=[sys.executable, str(script), *argv_tail], outputs=list(outputs))


class OnlyThese(BackendRouter):
    """A router with just the given backends: no entry points, no operator config, no probing cost."""

    def __init__(self, *backends: Any) -> None:
        self._given = backends
        super().__init__(config_path="/nonexistent/backends.toml")
        self._backends.clear()
        for backend in backends:
            self.register(backend)

    def _discover_entry_points(self) -> None:
        pass


def make_executor(tmp_path: Path, *backends: Any) -> tuple[EdgeDatabase, JobExecutor]:
    db = EdgeDatabase(tmp_path / "edge.db")
    return db, JobExecutor(db, OnlyThese(*backends), workdir_root=tmp_path / "work", media_root=tmp_path / "media")


def step(id: str, capability: str, inputs: Optional[dict] = None, deps: Sequence[str] = (), **kw: Any) -> StepSpec:
    return StepSpec(id=id, capability=capability, inputs=inputs or {}, depends_on=list(deps), **kw)


def spec(*steps: StepSpec, source: Optional[SourceSpec] = None) -> JobSpec:
    return JobSpec(source=source, steps=list(steps))


def ffmpeg_or_skip() -> str:
    binary = shutil.which("ffmpeg")
    if not binary:
        pytest.skip("ffmpeg not on PATH")
    return binary


def make_video(path: Path, *, seconds: float = 1, size: str = "320x240", audio: bool = False) -> Path:
    cmd = [ffmpeg_or_skip(), "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size={size}:rate=30"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:a", "aac"]
    subprocess.run([*cmd, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4", str(path)], check=True)
    return path


def video_backend(name: str = "render") -> CommandBackend:
    return CommandBackend(
        name=name, capabilities=[f"exec.command.{name}"], outputs=["{param.clip_id}.mp4"],
        argv_template=[ffmpeg_or_skip(), "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=30",
                       "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4", "{output}"])


def context(workdir: Path, **kw: Any) -> StepContext:
    return StepContext("job", 1, workdir, lambda pct, msg: None, **kw)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def until(condition: Callable[[], bool], timeout: float = 15.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("condition not reached")
