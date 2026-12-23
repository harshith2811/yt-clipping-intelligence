"""Child-process control: deadlines, cancellation and whole-tree termination."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger("ytc.edge.procs")

#: Environment variables that must not leak into external tools.
_SECRET_ENV_RE = re.compile(r"(?i)(token|secret|password|passwd|api_?key|credential|database_url|cookie|jwt)")


class ProcessCancelled(RuntimeError):
    """The job was cancelled; the process tree has already been terminated."""


def child_environment(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV_RE.search(k)}
    env.update(extra or {})
    return env


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _JOB_OBJECT_EXTENDED_LIMITS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER), ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("Basic", _BasicLimits), ("IoCounters", ctypes.c_ulonglong * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


class _ProcessGroup:
    """Everything a child starts, reachable even after the child itself has exited.

    ``taskkill /T`` walks parent ids, so it finds nothing once the root is gone. A job
    object does not depend on the root, and the kernel also kills its members if this
    daemon dies.
    """

    def __init__(self, proc: "subprocess.Popen[str]") -> None:
        self._proc = proc
        self._job: Optional[int] = None
        if sys.platform != "win32":
            return
        job = _k32.CreateJobObjectW(None, None)
        limits = _ExtendedLimits()
        limits.Basic.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (
            job
            and _k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))
            and _k32.AssignProcessToJobObject(job, int(proc._handle))  # type: ignore[attr-defined]
        ):
            self._job = job
            return
        # A very short-lived child may already be gone, which makes assignment fail.
        logger.debug("pid %d is not in a job object (error %d)", proc.pid, ctypes.get_last_error())
        if job:
            _k32.CloseHandle(job)

    def kill(self) -> None:
        if self._job is not None:
            _k32.TerminateJobObject(self._job, 1)
        kill_tree(self._proc)

    def close(self) -> None:
        if self._job is not None:
            _k32.CloseHandle(self._job)
            self._job = None


def kill_tree(proc: "subprocess.Popen[str]") -> None:
    """Terminate ``proc`` and every descendant still linked to it."""
    if sys.platform == "win32":
        if proc.poll() is not None:
            return  # the pid may already belong to an unrelated process
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()


async def run_process(
    argv: List[str],
    *,
    timeout: float,
    cwd: Path,
    cancelled: Optional[asyncio.Event] = None,
    env: Optional[Dict[str, str]] = None,
) -> "subprocess.CompletedProcess[str]":
    """Run ``argv`` without a shell. Raises on non-zero exit, timeout, or cancellation.

    On timeout, job cancellation or task cancellation the whole process tree is
    killed *and reaped* before this coroutine returns, so the caller may safely
    release the GPU slot.
    """
    if cancelled is not None and cancelled.is_set():
        raise ProcessCancelled("cancelled before start")

    if sys.platform == "win32":
        platform_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    else:
        platform_kwargs = {"start_new_session": True}
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=child_environment(env),
        cwd=str(cwd),
        **platform_kwargs,  # type: ignore[arg-type]
    )
    group = _ProcessGroup(proc)
    logger.debug("started pid %d: %s", proc.pid, Path(argv[0]).name)
    reader = asyncio.ensure_future(asyncio.to_thread(proc.communicate))
    watcher = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
    waiting = {reader} | ({watcher} if watcher else set())
    try:
        await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not reader.done():
            was_cancelled = bool(cancelled and cancelled.is_set())
            group.kill()
            await reader
            if was_cancelled:
                raise ProcessCancelled("cancelled while running")
            raise subprocess.TimeoutExpired(argv[0], timeout)
        stdout, stderr = reader.result()
    except asyncio.CancelledError:
        group.kill()
        await asyncio.shield(reader)
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
        group.close()
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, argv, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
