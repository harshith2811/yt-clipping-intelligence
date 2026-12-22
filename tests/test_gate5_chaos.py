"""Gate 5: Chaos, Resilience, and Resumption Test Suite.

Verifies:
- Windows file lock contention handled gracefully via retry decorator
- Process interruption / abort and atomic recovery from SQLite checkpoints
- Offline network drop buffering in local outbox and seamless reconnection drain
"""

import asyncio
import uuid
from pathlib import Path

import pytest

from ytc_edge.db import EdgeDatabase
from ytc_edge.executor import JobCancelled
from ytc_edge.files import retry_on_windows_file_lock
from ytc_edge_testkit import make_executor, script_backend, spec, step, until


def test_windows_file_locking_retry(tmp_path: Path):
    """Simulate Windows file lock (e.g. antivirus scanner) and verify @retry_on_windows_file_lock."""
    test_file = tmp_path / "locked_file.txt"
    test_file.write_text("initial_content", encoding="utf-8")

    attempts = 0

    @retry_on_windows_file_lock(max_retries=5, base_delay=0.05)
    def access_file():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            # Simulate PermissionError on Windows
            raise PermissionError("[WinError 32] The process cannot access the file because it is being used by another process")
        return test_file.read_text(encoding="utf-8")

    result = access_file()
    assert result == "initial_content"
    assert attempts == 3


def test_job_cancellation_and_resumption(tmp_path: Path):
    """Cancel while step 2 is running; the next attempt reuses step 1 and finishes."""
    log = tmp_path / "a.log"
    gate = tmp_path / "gate"
    a = script_backend(tmp_path, "a", f"import sys;open(r'{log}','a').write('x');open(sys.argv[1],'w').write('1')",
                       outputs=["a.txt"], argv_tail=["{output}"])
    b = script_backend(tmp_path, "b", f"import os,sys,time;open(sys.argv[2],'w').close()\n"
                                      f"while not os.path.exists(r'{gate}'): time.sleep(.05)\nopen(sys.argv[1],'w').write('2')",
                       outputs=["b.txt"], argv_tail=["{output}", str(tmp_path / "b.started")])
    _, executor = make_executor(tmp_path, a, b)
    job = str(uuid.uuid4())
    job_spec = spec(step("a", "exec.command.a"), step("b", "exec.command.b", deps=["a"]))

    async def interrupted():
        cancelled = asyncio.Event()
        task = asyncio.create_task(executor.execute_job(job, 1, job_spec, cancelled_event=cancelled))
        await until((tmp_path / "b.started").exists)
        cancelled.set()
        with pytest.raises(JobCancelled, match="cancelled by operator"):
            await asyncio.wait_for(task, 5)
    asyncio.run(interrupted())
    assert not (tmp_path / "work" / job / "b.txt").exists()
    gate.touch()
    asyncio.run(executor.execute_job(job, 2, job_spec))
    assert log.read_text() == "x" and (tmp_path / "work" / job / "b.txt").read_text() == "2"


@pytest.mark.asyncio
async def test_network_outage_buffering_and_drain(tmp_path: Path):
    """When cloud connection drops, edge buffers events into SQLite outbox and drains upon reconnect."""
    db = EdgeDatabase(tmp_path / "edge.db")

    job_id = f"job_net_{uuid.uuid4().hex[:8]}"
    fence = 1

    # Edge commits events during offline period
    db.commit_stage_progress(job_id, fence, "DOWNLOADING", 10, "Fetching video", seq=1)
    db.commit_stage_progress(job_id, fence, "TRANSCRIBING", 50, "ASR processing", seq=2)
    db.commit_stage_progress(job_id, fence, "RENDERING", 80, "Encoding video", seq=3)

    unacked = db.fetch_unacked_events()
    assert len(unacked) == 3
    assert [e["stage"] for e in unacked] == ["DOWNLOADING", "TRANSCRIBING", "RENDERING"]

    # Simulate cloud reconnect: mock sync response acknowledging events 1 and 2
    acked_ids = [unacked[0]["event_id"], unacked[1]["event_id"]]
    db.mark_events_acked(acked_ids)

    remaining = db.fetch_unacked_events()
    assert len(remaining) == 1
    assert remaining[0]["stage"] == "RENDERING"

    # Acknowledge final event
    db.mark_events_acked([remaining[0]["event_id"]])
    assert len(db.fetch_unacked_events()) == 0
