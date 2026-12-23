"""Regression tests for every defect found in the 2026-11-24 audits (edge side)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import websockets

import ytc_backends.publishing.youtube as yt
from ytc_backends.ffmpeg import FFmpegBackend, validate_filtergraph
from ytc_backends.publishing.backend import SocialPublishBackend
from ytc_backends.publishing.common import NotSentError, OutcomeUnknownError
from ytc_backends.publishing.facebook import upload_facebook_reel
from ytc_backends.publishing.instagram import upload_instagram_reel
from ytc_backends.vision.reframe import compute_smart_crop_9x16
from ytc_edge import ingest, logging_setup
from ytc_edge.backend_api import ArtifactManager, StepResult
from ytc_edge.backends.command import CommandBackend
from ytc_edge.backends.http import HttpBackend
from ytc_edge.db import EdgeDatabase, PublishStateConflict
from ytc_edge.executor import JobCancelled, JobExecutionError
from ytc_edge.files import retry_on_windows_file_lock, sha256_file
from ytc_edge.realtime import RealtimeClient
from ytc_edge.router import BackendRouter
from ytc_edge.ssrf import SSRFError, is_ip_blocked, parse_ip, resolve_and_validate_host
from ytc_edge.sync import SyncLoop, battery_state
from ytc_protocol.job_spec import SourceSpec
from ytc_protocol.worker_protocol import (
    BatteryState,
    PublishIntentGrant,
    PublishState,
    RealtimeGrant,
    WorkerCommand,
    find_credential,
    publish_metadata_hash,
)
from ytc_edge_testkit import (
    OnlyThese,
    context,
    ffmpeg_or_skip,
    make_executor,
    make_video,
    run,
    script_backend,
    spec,
    step,
    until,
    video_backend,
)

SLEEP = "import sys,time;open(sys.argv[1]+'/started','w').close();time.sleep(30)"


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))


def job_id() -> str:
    return str(uuid.uuid4())


# ===================================================================== remote code execution

def test_no_command_capability_exists_without_local_configuration(tmp_path):
    caps = OnlyThese().get_supported_capabilities()
    assert not [c for c in caps if c.startswith("exec.")]
    real = BackendRouter(config_path=tmp_path / "none.toml")
    assert not [c for c in real.get_supported_capabilities() if c.startswith("exec.")]


def test_payload_cannot_supply_argv(tmp_path):
    marker = tmp_path / "pwned"
    backend = script_backend(tmp_path, "safe", "print('safe')")
    _, ex = make_executor(tmp_path, backend)
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, spec(step("a", "exec.command.safe", {
            "argv": [sys.executable, "-c", f"open(r'{marker}','w')"]}))))
    assert err.value.retryable is False and not marker.exists()


@pytest.mark.parametrize("value", ["--exec=calc", "a;b", "$(x)", "../../x", "a|b", "a\nb", "C:\\x", ""])
def test_string_parameters_cannot_inject(tmp_path, value):
    backend = script_backend(tmp_path, "p", "print(1)", argv_tail=["{param.name}"])
    with pytest.raises(ValueError):
        run(backend.run(step("a", "exec.command.p", {"params": {"name": value}}), context(tmp_path)))


@pytest.mark.parametrize("value", ["5", 1.5, True, None])
def test_typed_parameters_are_enforced(tmp_path, value):
    backend = script_backend(tmp_path, "p", "print(1)", argv_tail=["{param.n:int}"])
    with pytest.raises(ValueError):
        run(backend.run(step("a", "exec.command.p", {"params": {"n": value}}), context(tmp_path)))


def test_unknown_placeholder_is_a_configuration_error():
    with pytest.raises(ValueError, match="unknown placeholder"):
        CommandBackend("x", ["exec.command.x"], ["tool", "{anything}"])


def test_broken_toml_entry_does_not_disable_its_neighbours(tmp_path):
    cfg = tmp_path / "backends.toml"
    cfg.write_text(
        '[backends.command.bad]\ncapabilities=["exec.command.bad"]\nargv=["x","{nope}"]\n'
        f'[backends.command.good]\ncapabilities=["exec.command.good"]\nargv=[{json.dumps(sys.executable)},"-V"]\n',
        encoding="utf-8")
    assert "exec.command.good" in BackendRouter(config_path=cfg).get_supported_capabilities()


def test_child_processes_do_not_inherit_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "leak")
    monkeypatch.setenv("DATABASE_URL", "leak")
    backend = script_backend(tmp_path, "env", "import os;print(sorted(k for k in os.environ if os.environ[k]=='leak'))")
    result = run(backend.run(step("a", "exec.command.env"), context(tmp_path)))
    assert result.outputs["stdout"].strip() == "[]"


# ===================================================================== filesystem confinement

@pytest.mark.parametrize("name", ["../x", "a/b", "a\\b", "C:x", "x:ads", "nul.mp4", ".hidden", "", "x.", "a" * 200])
def test_artifact_names_are_plain_filenames(tmp_path, name):
    with pytest.raises(ValueError):
        ArtifactManager(tmp_path).open_part(name)


def test_inputs_are_confined_to_workdir_and_media_library(tmp_path):
    work, media, outside = tmp_path / "w", tmp_path / "m", tmp_path / "secret.txt"
    for d in (work, media):
        d.mkdir()
    outside.write_text("s")
    (media / "ok.mp4").write_text("x")
    ctx = context(work, media_root=media)
    assert ctx.resolve_input(str(media / "ok.mp4")).name == "ok.mp4"
    for bad in (str(outside), "../secret.txt", str(work / ".." / "secret.txt")):
        with pytest.raises(ValueError):
            ctx.resolve_input(bad)


@pytest.mark.parametrize("uri", ["{abs}", "../secret.txt", "ref://../secret.txt"])
def test_local_ref_cannot_leave_the_media_library(tmp_path, uri):
    secret = tmp_path / "secret.txt"
    secret.write_text("s")
    _, ex = make_executor(tmp_path, script_backend(tmp_path, "a", "print(1)", argv_tail=["{input}"]))
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, spec(
            step("a", "exec.command.a", {"input_ref": "@source"}),
            source=SourceSpec(kind="local_ref", uri=uri.replace("{abs}", str(secret))))))
    assert err.value.error_code == "SOURCE_FORBIDDEN" and not err.value.retryable


@pytest.mark.parametrize("graph", ["movie=/etc/passwd", "crop=1:1,drawtext=textfile=/x", "null,ass=x", "sendcmd=f=x",
                                   "[0:v]movie=x[outv]", "crop='1,movie=x", "crop=1:1\\,movie=x", "amovie=x"])
def test_job_supplied_filters_cannot_read_files(graph):
    with pytest.raises(ValueError):
        validate_filtergraph(graph)


# ===================================================================== media verification

def test_garbage_is_never_promoted_as_video(tmp_path):
    ffmpeg_or_skip()
    manager = ArtifactManager(tmp_path)
    manager.open_part("v_c1.mp4").write_bytes(b"not a video" * 100)
    with pytest.raises(ValueError):
        manager.promote("v_c1.mp4", verify="ffprobe")
    assert not (tmp_path / "v_c1.mp4").exists()


def test_audio_only_is_not_a_video(tmp_path):
    manager = ArtifactManager(tmp_path)
    subprocess.run([ffmpeg_or_skip(), "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-f", "wav",
                    str(manager.open_part("a_c1.mp4"))], check=True)
    with pytest.raises(ValueError):
        manager.promote("a_c1.mp4", verify="ffprobe")


def test_truncated_video_is_refused(tmp_path):
    manager = ArtifactManager(tmp_path)
    data = make_video(tmp_path / "full.mp4").read_bytes()
    manager.open_part("t_c1.mp4").write_bytes(data[: len(data) // 2])
    with pytest.raises(ValueError):
        manager.promote("t_c1.mp4", verify="ffprobe")


def test_recorded_dimensions_and_duration_are_measured(tmp_path):
    manager = ArtifactManager(tmp_path)
    make_video(tmp_path / "v_c1.mp4.part", seconds=2, size="320x240")
    info = manager.promote("v_c1.mp4", verify="ffprobe")
    assert (info.width, info.height, info.is_video) == (320, 240, True)
    assert info.duration_s == pytest.approx(2.0, abs=0.1)


def test_ffprobe_json_parsing(monkeypatch, tmp_path):
    """The ffprobe path (not installed on every machine) must read dimensions correctly."""
    from ytc_edge import media

    payload = {"format": {"duration": "1.5"}, "streams": [
        {"codec_type": "video", "codec_name": "mjpeg", "width": 9, "height": 9, "disposition": {"attached_pic": 1}},
        {"codec_type": "audio", "codec_name": "aac"},
        {"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920, "avg_frame_rate": "30000/1001"}]}
    monkeypatch.setattr(media, "_run", lambda argv, t: subprocess.CompletedProcess(argv, 0, json.dumps(payload), ""))
    info = media._probe_ffprobe("ffprobe", tmp_path)
    assert (info.width, info.height, info.codec, info.has_audio) == (1080, 1920, "h264", True)
    assert info.fps == pytest.approx(29.97, abs=0.01)


# ===================================================================== source ingestion

def _serve_bytes(monkeypatch, handler):
    monkeypatch.setattr(ingest, "validate_url", lambda u: u)
    monkeypatch.setattr(ingest, "create_safe_client",
                        lambda **k: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_interrupted_download_is_never_reused(tmp_path, monkeypatch):
    full = make_video(tmp_path / "src.mp4", seconds=3).read_bytes()
    calls = []

    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield full[: len(full) // 2]
            raise httpx.ReadError("wifi drop")

    def handler(request):
        calls.append(1)
        return httpx.Response(200, stream=Cut()) if len(calls) == 1 else httpx.Response(200, content=full)

    _serve_bytes(monkeypatch, handler)
    reader = script_backend(tmp_path, "size", "import os,sys;print(os.path.getsize(sys.argv[1]))", argv_tail=["{input}"])
    _, ex = make_executor(tmp_path, reader)
    job = job_id()
    s = spec(step("a", "exec.command.size", {"input_ref": "@source"}), source=SourceSpec(kind="url", uri="https://e.com/v.mp4"))
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job, 1, s))
    assert err.value.retryable and not (tmp_path / "work" / job / "source.media").exists()
    run(ex.execute_job(job, 2, s))
    assert (tmp_path / "work" / job / "source.media").read_bytes() == full


def test_html_is_not_accepted_as_media(tmp_path, monkeypatch):
    ffmpeg_or_skip()
    _serve_bytes(monkeypatch, lambda r: httpx.Response(200, html="<html>watch page</html>"))
    with pytest.raises(ingest.IngestError) as err:
        run(ingest.fetch_source("https://e.com/v", tmp_path / "d", cancelled=asyncio.Event(), progress=lambda p, m: None))
    assert not err.value.retryable and list(tmp_path.iterdir()) == []


def test_oversized_download_is_stopped(tmp_path, monkeypatch):
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b"x" * 65536
    _serve_bytes(monkeypatch, lambda r: httpx.Response(200, stream=Endless()))
    with pytest.raises(ingest.IngestError, match="maximum size"):
        run(ingest.fetch_source("https://e.com/v", tmp_path / "d", cancelled=asyncio.Event(),
                                progress=lambda p, m: None, max_bytes=1_000_000))


def test_ingest_preserves_other_attempts_scratch(tmp_path, monkeypatch):
    existing = tmp_path / "d.download.part"
    existing.mkdir()
    marker = existing / "in-progress"
    marker.write_text("another attempt", encoding="utf-8")
    _serve_bytes(monkeypatch, lambda r: httpx.Response(200, content=b"not media"))
    with pytest.raises(ingest.IngestError, match="not media"):
        run(ingest.fetch_source("https://e.com/v", tmp_path / "d",
                                cancelled=asyncio.Event(), progress=lambda p, m: None))
    assert marker.read_text(encoding="utf-8") == "another attempt"


def test_platform_urls_go_through_ytdlp_without_generic_extractor(tmp_path, monkeypatch):
    seen = {}

    async def fake(argv, **kw):
        seen["argv"] = argv
        make_video(Path(argv[argv.index("-P") + 1]) / "source.mp4")
    monkeypatch.setattr(ingest, "run_process", fake)
    monkeypatch.setattr(ingest, "validate_ytdlp_url", lambda u: u)
    run(ingest.fetch_source("https://www.youtube.com/watch?v=dQw4w9WgXcQ", tmp_path / "d", cancelled=asyncio.Event(),
                            progress=lambda p, m: None))
    assert "yt_dlp" in seen["argv"] and "all,-generic" in seen["argv"] and "--ignore-config" in seen["argv"]
    assert seen["argv"][-2:] == ["--", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]
    assert (tmp_path / "d").is_file()


@pytest.mark.parametrize("url,expected", [("https://youtu.be/x", True), ("https://m.youtube.com/x", True),
                                          ("https://notyoutube.com/x", False), ("https://youtube.com.evil.io/x", False)])
def test_ytdlp_host_matching(url, expected):
    assert ingest.uses_ytdlp(url) is expected


def test_source_is_not_fetched_unless_a_step_uses_it(tmp_path, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("must not download")
    monkeypatch.setattr("ytc_edge.executor.fetch_source", boom)
    _, ex = make_executor(tmp_path, script_backend(tmp_path, "a", "print(1)"))
    run(ex.execute_job(job_id(), 1, spec(step("a", "exec.command.a"), source=SourceSpec(kind="url", uri="https://e.com/x"))))


# ===================================================================== checkpoints and DAG

def _counting_backend(tmp_path, name, output):
    log = tmp_path / f"{name}.log"
    return log, script_backend(
        tmp_path, name, f"import sys;open(r'{log}','a').write('x');open(sys.argv[1],'w').write('data')",
        outputs=[output], argv_tail=["{output}"])


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
def test_changed_artifacts_are_recomputed_with_their_dependents(tmp_path, damage):
    log_a, a = _counting_backend(tmp_path, "a", "a.bin")
    log_b, b = _counting_backend(tmp_path, "b", "b.bin")
    log_c, c = _counting_backend(tmp_path, "c", "c.bin")
    _, ex = make_executor(tmp_path, a, b, c)
    job = job_id()
    s = spec(step("a", "exec.command.a"), step("b", "exec.command.b", deps=["a"]), step("c", "exec.command.c"))
    run(ex.execute_job(job, 1, s))
    run(ex.execute_job(job, 2, s))
    assert [p.read_text() for p in (log_a, log_b, log_c)] == ["x", "x", "x"]  # everything verified and reused
    target = tmp_path / "work" / job / "a.bin"
    target.unlink() if damage == "delete" else target.write_text("CORRUPTED")
    run(ex.execute_job(job, 3, s))
    assert [p.read_text() for p in (log_a, log_b, log_c)] == ["xx", "xx", "x"]
    assert target.read_text() == "data"


def test_checkpoints_cover_any_backend_output_shape(tmp_path):
    runs = []

    class Custom:
        name = "custom"

        def probe(self):
            from ytc_edge.backend_api import ProbeResult
            return ProbeResult("custom", True, ["render.h264.libx264"])

        def input_model(self, capability):
            return None

        async def run(self, s, ctx):
            runs.append(1)
            ctx.artifacts.open_part("v_c1.mp4").write_text("x")
            info = await ctx.promote("v_c1.mp4")
            return StepResult(s.id, "completed", {"anything": {"nested": [str(info.path)]}})

    _, ex = make_executor(tmp_path, Custom())
    job = job_id()
    s = spec(step("a", "render.h264.libx264"))
    run(ex.execute_job(job, 1, s))
    (tmp_path / "work" / job / "v_c1.mp4").write_text("CORRUPTED")
    run(ex.execute_job(job, 2, s))
    assert len(runs) == 2


def test_valid_dag_runs_in_dependency_order(tmp_path):
    first = script_backend(tmp_path, "first", "import sys;open(sys.argv[1]+'/f','w').close()")
    second = script_backend(tmp_path, "second", "import sys,os;assert os.path.exists(sys.argv[1]+'/f')")
    _, ex = make_executor(tmp_path, first, second)
    run(ex.execute_job(job_id(), 1, spec(step("b", "exec.command.second", deps=["a"]), step("a", "exec.command.first"))))


def test_only_verified_videos_reach_the_manifest(tmp_path):
    _, text = _counting_backend(tmp_path, "text", "fake_c1.txt")
    _, ex = make_executor(tmp_path, text, video_backend())
    manifests = run(ex.execute_job(job_id(), 1, spec(
        step("a", "exec.command.text"), step("b", "exec.command.render", {"params": {"clip_id": "real_c2"}}))))
    assert [(m.clip_id, m.width, m.height) for m in manifests] == [("real_c2", 320, 240)]


def test_step_deadline_kills_the_process(tmp_path):
    _, ex = make_executor(tmp_path, script_backend(tmp_path, "slow", SLEEP))
    started = time.monotonic()
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, spec(step("a", "exec.command.slow", timeout_s=2))))
    assert err.value.error_code == "STEP_TIMEOUT" and time.monotonic() - started < 15


def test_ffmpeg_honours_the_step_deadline(tmp_path):
    ffmpeg_or_skip()
    media = tmp_path / "media"
    media.mkdir()
    make_video(media / "v.mp4", seconds=20, size="1920x1080")
    _, ex = make_executor(tmp_path, FFmpegBackend())
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, spec(
            step("a", "render.h264.libx264", {"video_path": "@source", "crop_filter": "scale=3840:2160",
                                              "output_name": "x_c1.mp4"}, timeout_s=1),
            source=SourceSpec(kind="local_ref", uri="v.mp4"))))
    assert err.value.error_code == "STEP_TIMEOUT"


def test_credentials_in_a_payload_are_refused(tmp_path):
    _, ex = make_executor(tmp_path, script_backend(tmp_path, "a", "print(1)"))
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, spec(step("a", "exec.command.a", {"params": {"access_token": "x"}}))))
    assert err.value.error_code == "CREDENTIAL_IN_PAYLOAD" and not err.value.retryable


@pytest.mark.parametrize("data,found", [
    ({"a": [{"refresh_token": 1}]}, True), ({"h": {"Authorization": "x"}}, True), ({"x": "Bearer abcdefghijklmnopqrst"}, True),
    ({"x": "ya29.abcdefghijkl"}, True), ({"api_key": "x"}, True), ({"title": "The secret of tokens"}, False),
    ({"tokens_used": 4, "cookies_baked": 1, "video_id": "dQw4w9WgXcQ"}, False)])
def test_credential_detection(data, found):
    assert bool(find_credential(data)) is found


# ===================================================================== sync loop

def make_loop(tmp_path, *backends):
    db, ex = make_executor(tmp_path, *backends)
    return db, SyncLoop("http://cloud.test", uuid.uuid4(), "token", db, ex.router, ex)


def payload(capability, inputs=None):
    return {"steps": [{"id": "a", "capability": capability, "inputs": inputs or {}}]}


def response(**kw):
    body = {"server_time": "2026-11-24T00:00:00Z", "acked_event_ids": [], "rejected_event_ids": [], "rejections": [],
            "leases": [], "claimed_jobs": [], "commands": [], "next_sync_seconds": 15, "policy_version": 1}
    return {**body, **kw}


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_abandoned_run_cannot_remove_its_successors_lease(tmp_path):
    db, loop = make_loop(tmp_path, script_backend(tmp_path, "slow", SLEEP))
    job = uuid.uuid4()

    async def scenario():
        loop._dispatch_job(job, 1, payload("exec.command.slow"))
        marker = tmp_path / "work" / str(job) / "started"
        await until(marker.exists)
        assert loop.get_capacity().heavy_slots_free == 0
        await loop._handle_command(WorkerCommand(type="ABANDON_JOB", job_id=job, reason="stale"))
        assert loop._active_leases == {}
        assert loop.get_capacity().heavy_slots_free == 0  # the process is not gone yet
        marker.unlink()
        loop._dispatch_job(job, 2, payload("exec.command.slow"))
        await until(marker.exists)
        assert loop._active_leases == {job: 2} and len(loop._runs) == 1
        await loop._shutdown()

    run(scenario())
    assert [e for e in db.fetch_unacked_events() if e["type"].startswith("JOB_")] == []


def test_cancel_kills_the_process_then_reports_with_the_real_fence(tmp_path):
    db, loop = make_loop(tmp_path, script_backend(tmp_path, "slow", SLEEP))
    job = uuid.uuid4()

    async def scenario():
        loop._dispatch_job(job, 3, payload("exec.command.slow"))
        await until((tmp_path / "work" / str(job) / "started").exists)
        began = time.monotonic()
        await loop._handle_command(WorkerCommand(type="CANCEL_JOB", job_id=job, reason="user"))
        assert loop._active_leases == {job: 3}  # still ours until it has really stopped
        await until(lambda: not loop._runs)
        assert time.monotonic() - began < 5

    run(scenario())
    terminal = [e for e in db.fetch_unacked_events() if e["type"].startswith("JOB_")]
    assert [(e["type"], e["fence"]) for e in terminal] == [("JOB_CANCELED", 3)]


def test_cancel_for_a_job_we_do_not_hold_is_harmless(tmp_path):
    db, loop = make_loop(tmp_path)
    run(loop._handle_command(WorkerCommand(type="CANCEL_JOB", job_id=uuid.uuid4(), reason="x")))
    assert db.fetch_unacked_events() == []


def test_replayed_claim_is_not_started_twice(tmp_path):
    _, loop = make_loop(tmp_path, script_backend(tmp_path, "slow", SLEEP))
    job = uuid.uuid4()

    async def scenario():
        for _ in range(2):
            loop._dispatch_job(job, 1, payload("exec.command.slow"))
        assert len(loop._runs) == 1
        await loop._shutdown()
    run(scenario())


def test_malformed_outbox_events_never_stop_the_sync(tmp_path):
    db, loop = make_loop(tmp_path)
    with sqlite3.connect(db.path) as conn:
        conn.execute("INSERT INTO local_outbox (event_id, event_type, job_id, fence, payload_json, created_at) VALUES "
                     "('evt_legacybad1', 'X', 'j', 0, ?, 'now')",
                     (json.dumps({"event_id": "evt_legacybad1", "type": "JOB_CANCELED", "fence": 0}),))
    sent = []

    async def scenario():
        async with client_for(lambda r: (sent.append(json.loads(r.content)), httpx.Response(200, json=response()))[1]) as c:
            await loop._perform_sync(c)
    run(scenario())
    assert sent[0]["events"] == [] and db.get_quarantined_events()[0]["quarantine_reason"].startswith("LOCAL_INVALID")


def test_progress_messages_are_always_deliverable(tmp_path):
    db = EdgeDatabase(tmp_path / "e.db")
    db.commit_stage_progress(job_id(), 1, "RENDERING", 250, "x" * 1000)
    events = db.fetch_deliverable_events()
    assert len(events) == 1 and len(events[0]["message"]) <= 280 and events[0]["progress_percent"] == 100


def test_unanswered_request_is_resent_byte_for_byte_even_after_restart(tmp_path):
    db, loop = make_loop(tmp_path)
    seen = []

    def handler(request):
        seen.append((request.headers["idempotency-key"], request.content))
        if len(seen) == 1:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=response())

    async def first():
        async with client_for(handler) as c:
            with pytest.raises(httpx.ReadTimeout):
                await loop._perform_sync(c)
    run(first())
    db.commit_stage_progress(job_id(), 1, "RENDERING", 5, "new event since")  # state moves on meanwhile
    restarted = SyncLoop("http://cloud.test", loop.device_id, "token", EdgeDatabase(db.path), loop.router, loop.executor)

    async def second():
        async with client_for(handler) as c:
            await restarted._perform_sync(c)
            await restarted._perform_sync(c)
    run(second())
    assert seen[0] == seen[1] and seen[2][0] != seen[1][0]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_definitive_refusal_is_not_resent_forever(tmp_path, status):
    _, loop = make_loop(tmp_path)
    keys = []

    async def scenario():
        async with client_for(lambda r: (keys.append(r.headers["idempotency-key"]), httpx.Response(status, json={}))[1]) as c:
            for _ in range(2):
                with pytest.raises(httpx.HTTPStatusError):
                    await loop._perform_sync(c)
    run(scenario())
    assert keys[0] != keys[1]


@pytest.mark.parametrize("status", [429, 500, 503])
def test_transient_failure_keeps_the_same_request(tmp_path, status):
    _, loop = make_loop(tmp_path)
    keys = []

    async def scenario():
        async with client_for(lambda r: (keys.append(r.headers["idempotency-key"]), httpx.Response(status, json={}))[1]) as c:
            for _ in range(2):
                with pytest.raises(httpx.HTTPStatusError):
                    await loop._perform_sync(c)
    run(scenario())
    assert keys[0] == keys[1]


def test_one_refused_event_is_isolated_and_dead_lettered(tmp_path):
    db, loop = make_loop(tmp_path)
    for i in range(7):
        db.commit_stage_progress(job_id(), 1, "RENDERING", i, "poison" if i == 4 else "ok")
    delivered = []

    def handler(request):
        events = json.loads(request.content)["events"]
        if any(e["message"] == "poison" for e in events):
            return httpx.Response(422, json={})
        delivered.extend(e["event_id"] for e in events)
        return httpx.Response(200, json=response(acked_event_ids=[e["event_id"] for e in events]))

    async def scenario():
        async with client_for(handler) as c:
            for _ in range(20):
                try:
                    await loop._perform_sync(c)
                except httpx.HTTPStatusError:
                    pass
    run(scenario())
    assert len(set(delivered)) == 6 and db.fetch_unacked_events() == []
    assert [q["quarantine_reason"] for q in db.get_quarantined_events()] == ["HTTP_422"]


def test_invalid_jobspec_fails_without_retry(tmp_path):
    db, loop = make_loop(tmp_path)

    async def scenario():
        loop._dispatch_job(uuid.uuid4(), 1, {"nonsense": True})
        await until(lambda: not loop._runs)
    run(scenario())
    event = [e for e in db.fetch_unacked_events() if e["type"] == "JOB_FAILED"][0]
    assert event["error_code"] == "INVALID_JOBSPEC" and event["retryable"] is False


def test_capability_probe_is_cached_and_never_blocks_the_loop(tmp_path):
    class SlowProbe:
        name = "slow"
        probes = 0

        def probe(self):
            from ytc_edge.backend_api import ProbeResult
            SlowProbe.probes += 1
            time.sleep(0.8)
            return ProbeResult("slow", True, ["render.h264.libx264"])

        def input_model(self, c):
            return None

        async def run(self, s, c):
            raise NotImplementedError

    _, loop = make_loop(tmp_path, SlowProbe())
    stalls = []

    async def scenario():
        async def ticker():
            last = time.perf_counter()
            while True:
                await asyncio.sleep(0.02)
                stalls.append(time.perf_counter() - last)
                last = time.perf_counter()
        t = asyncio.create_task(ticker())
        async with client_for(lambda r: httpx.Response(200, json=response())) as c:
            for _ in range(3):
                await loop._perform_sync(c)
        t.cancel()
    run(scenario())
    assert SlowProbe.probes == 1 and max(stalls) < 0.5


def test_battery_state_is_a_contract_value():
    assert isinstance(battery_state(), BatteryState)


def test_heartbeat_reports_real_realtime_state(tmp_path):
    _, loop = make_loop(tmp_path)
    loop.realtime = RealtimeClient(lambda: None)
    assert loop.get_heartbeat().realtime_connected is False


# ===================================================================== database

def test_old_databases_are_migrated_with_their_data(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE artifacts (clip_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, sha256 TEXT NOT NULL, "
                  "path TEXT NOT NULL, duration_s REAL, width INTEGER, height INTEGER, byte_size INTEGER, verified_at TEXT NOT NULL)")
        c.execute("INSERT INTO artifacts VALUES ('v_c1','j1','aa','p',1,1,1,1,'t')")
    db = EdgeDatabase(path)
    db.record_artifact("v_c1", "j2", "b" * 64, "p2", 1, 1, 1, 1)
    assert db.get_job_artifacts("j1")[0]["sha256"] == "aa" and db.get_job_artifacts("j2")[0]["sha256"] == "b" * 64
    EdgeDatabase(path)  # idempotent


def test_connections_are_closed(tmp_path):
    db = EdgeDatabase(tmp_path / "e.db")
    for _ in range(50):
        db.fetch_unacked_events()
    (tmp_path / "e.db").rename(tmp_path / "moved.db")  # would fail on Windows with an open handle


def test_only_lock_errors_are_retried():
    attempts = []

    @retry_on_windows_file_lock(max_retries=3, base_delay=0.01)
    def missing():
        attempts.append(1)
        raise FileNotFoundError(2, "gone")
    with pytest.raises(FileNotFoundError):
        missing()
    assert len(attempts) == 1


# ===================================================================== publishing

def grant_for(path, *, platform="youtube", dest="default", metadata=None, state="APPROVED", sha=None) -> PublishIntentGrant:
    return PublishIntentGrant(
        intent_id=uuid.uuid4(), clip_id="vid_c1", platform=platform, destination_ref=dest, state=state,
        artifact_sha256=sha or sha256_file(path), metadata_hash=publish_metadata_hash(platform, dest, metadata or {"title": "T"}),
        approved_by=uuid.uuid4(), approved_at="2026-11-24T00:00:00Z")


@pytest.fixture
def pub(tmp_path, monkeypatch):
    """A publishing executor with one locally rendered artifact and a stored token."""
    clip = tmp_path / "vid_c1.mp4"
    clip.write_bytes(b"0" * 1000)
    db, ex = make_executor(tmp_path, SocialPublishBackend())
    db.record_artifact("vid_c1", "j", sha256_file(clip), str(clip), 1, 1, 1, 1000)
    secrets = {"youtube_token": "t", "instagram_token:123": "t", "facebook_token:page1": "t"}
    monkeypatch.setattr("ytc_edge.backend_api.load_secret", secrets.get)
    return db, ex, clip


def publish_spec(grant, verb="publish", **inputs):
    return spec(step("p", f"{verb}.{grant.platform.value}", {"intent_id": str(grant.intent_id), "title": "T", **inputs}))


def patch_client(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(handler)))


def yt_handler(put):
    def handler(request):
        if "uploadType" in str(request.url):
            return httpx.Response(200, headers={"Location": "https://u.example/s"})
        return put(request)
    return handler


def test_publish_without_a_cloud_grant_is_refused(pub, monkeypatch):
    _, ex, clip = pub
    patch_client(monkeypatch, lambda r: pytest.fail("network must not be touched"))
    g = grant_for(clip)
    with pytest.raises(JobExecutionError) as err:  # payload asserts everything, cloud granted nothing
        run(ex.execute_job(job_id(), 1, publish_spec(g, approval_sha256=sha256_file(clip), video_path=str(clip))))
    assert err.value.error_code == "APPROVAL_REQUIRED" and not err.value.retryable


@pytest.mark.parametrize("change", ["metadata", "artifact", "platform"])
def test_anything_not_approved_is_refused(pub, monkeypatch, change):
    _, ex, clip = pub
    patch_client(monkeypatch, lambda r: pytest.fail("network must not be touched"))
    g = grant_for(clip, sha="a" * 64 if change == "artifact" else None)
    s = publish_spec(g)
    if change == "metadata":
        s = publish_spec(g, description="edited after approval")
    if change == "platform":
        s = spec(step("p", "publish.facebook", {"intent_id": str(g.intent_id), "title": "T"}))
    with pytest.raises(JobExecutionError) as err:
        run(ex.execute_job(job_id(), 1, s, publish_intents=[g]))
    assert not err.value.retryable


def test_file_changed_after_approval_is_refused(pub, monkeypatch):
    _, ex, clip = pub
    patch_client(monkeypatch, lambda r: pytest.fail("network must not be touched"))
    g = grant_for(clip)
    clip.write_bytes(b"1" * 1000)
    with pytest.raises(JobExecutionError, match="APPROVAL_HASH_MISMATCH"):
        run(ex.execute_job(job_id(), 1, publish_spec(g), publish_intents=[g]))


def test_successful_publish_reports_published(pub, monkeypatch):
    db, ex, clip = pub
    patch_client(monkeypatch, yt_handler(lambda r: httpx.Response(200, json={"id": "LIVE"})))
    g = grant_for(clip)
    loop = SyncLoop("http://x", uuid.uuid4(), "t", db, ex.router, ex)

    async def scenario():
        loop._dispatch_job(uuid.uuid4(), 1, publish_spec(g).model_dump(mode="json"), [g])
        await until(lambda: not loop._runs)
    run(scenario())
    event = [e for e in db.fetch_unacked_events() if e["type"] == "JOB_SUCCEEDED"][0]
    assert event["publish_results"][0]["state"] == "PUBLISHED" and event["publish_results"][0]["provider_video_id"] == "LIVE"


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError])
def test_ambiguous_upload_is_blocked_not_retried(pub, monkeypatch, error):
    db, ex, clip = pub
    sessions = []

    def handler(request):
        if "uploadType" in str(request.url):
            sessions.append(1)
            return httpx.Response(200, headers={"Location": "https://u.example/s"})
        raise error("lost after bytes")
    patch_client(monkeypatch, handler)
    g = grant_for(clip)
    loop = SyncLoop("http://x", uuid.uuid4(), "t", db, ex.router, ex)

    async def scenario():
        for fence in (1, 2):  # even if the cloud were to hand the job out again
            loop._dispatch_job(uuid.UUID(int=7), fence, publish_spec(g).model_dump(mode="json"), [g])
            await until(lambda: not loop._runs)
    run(scenario())
    terminal = [e for e in db.fetch_unacked_events() if e["type"].startswith("JOB_")]
    assert [e["type"] for e in terminal] == ["JOB_BLOCKED", "JOB_BLOCKED"]
    assert all(e["error_code"] == "OUTCOME_UNKNOWN" and e["blocked_reason"] == "POLICY" for e in terminal)
    assert all(e["publish_results"][0]["state"] == "RECONCILE_REQUIRED" for e in terminal)
    assert len(sessions) == 1 and db.get_publish_intent(str(g.intent_id))["state"] == "RECONCILE_REQUIRED"


def test_real_socket_disconnect_after_full_body(tmp_path):
    """The server reads everything, then closes without answering."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    port = server.getsockname()[1]
    received = []

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            conn.settimeout(3)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    data += conn.recv(65536)
                head, body = data.split(b"\r\n\r\n", 1)
                length = int(re.search(rb"\r\ncontent-length: (\d+)", head.lower()).group(1))
                while len(body) < length:
                    body += conn.recv(65536)
                if head.startswith(b"POST"):
                    conn.sendall(b"HTTP/1.1 200 OK\r\nLocation: http://127.0.0.1:%d/s\r\nContent-Length: 0\r\n"
                                 b"Connection: close\r\n\r\n" % port)
                else:
                    received.append(len(body))
            finally:
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"0" * 1000)
    db = EdgeDatabase(tmp_path / "e.db")
    original, yt.UPLOAD_INIT_URL = yt.UPLOAD_INIT_URL, f"http://127.0.0.1:{port}/i?uploadType=resumable"
    try:
        with pytest.raises(OutcomeUnknownError):
            run(yt.upload_youtube_short(clip, "t", "x", db=db, intent_id="i", approval_sha256=sha256_file(clip)))
    finally:
        yt.UPLOAD_INIT_URL = original
        server.close()
    assert received == [1000] and db.get_publish_intent("i")["state"] == "RECONCILE_REQUIRED"


@pytest.mark.parametrize("platform", ["instagram", "facebook"])
def test_meta_disconnect_on_the_publishing_call(tmp_path, platform):
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"0" * 100)
    db = EdgeDatabase(tmp_path / "e.db")

    def handler(request):
        url = str(request.url)
        if "media_publish" in url or b'"finish"' in request.content:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if "video_reels" in url:
            return httpx.Response(200, json={"video_id": "1", "upload_url": "https://u.example/b"})
        if "/media" in url:
            return httpx.Response(200, json={"id": "c", "uri": "https://u.example/b"})
        return httpx.Response(200, json={"status_code": "FINISHED"})
    client = client_for(handler)
    common = dict(video_path=clip, access_token="t", approval_sha256=sha256_file(clip), db=db, intent_id="i", client=client)
    with pytest.raises(OutcomeUnknownError):
        if platform == "instagram":
            run(upload_instagram_reel(**common, ig_user_id="1"))
        else:
            run(upload_facebook_reel(**common, page_id="1"))
    assert db.get_publish_intent("i")["state"] == "RECONCILE_REQUIRED"


def test_instagram_never_publishes_an_unfinished_container(tmp_path, monkeypatch):
    import ytc_backends.publishing.instagram as ig
    monkeypatch.setattr(ig, "POLL_INTERVAL_S", 0)
    monkeypatch.setattr(ig, "POLL_ATTEMPTS", 3)
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"0" * 100)
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "/media" in str(request.url):
            return httpx.Response(200, json={"id": "c", "uri": "https://u.example/b"})
        return httpx.Response(200, json={"status_code": "IN_PROGRESS"})
    with pytest.raises(NotSentError):
        run(upload_instagram_reel(clip, "t", "1", approval_sha256=sha256_file(clip), client=client_for(handler)))
    assert not [c for c in calls if "media_publish" in c]


def test_failure_before_sending_is_safe_to_retry(tmp_path):
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"0" * 100)
    db = EdgeDatabase(tmp_path / "e.db")
    kw = dict(db=db, intent_id="i", approval_sha256=sha256_file(clip))

    def down(request):
        raise httpx.ConnectError("offline")
    with pytest.raises(NotSentError) as err:
        run(yt.upload_youtube_short(clip, "t", "x", client=client_for(down), **kw))
    assert err.value.retryable and db.get_publish_intent("i")["state"] == "NOT_SENT"
    ok = client_for(yt_handler(lambda r: httpx.Response(200, json={"id": "v"})))
    assert run(yt.upload_youtube_short(clip, "t", "x", client=ok, **kw))["video_id"] == "v"
    with pytest.raises(PublishStateConflict):
        run(yt.upload_youtube_short(clip, "t", "x", client=ok, **kw))


@pytest.mark.parametrize("state", ["UPLOADING", "RECONCILE_REQUIRED", "PUBLISHED"])
def test_local_state_is_never_reset_by_a_new_attempt(tmp_path, state):
    db = EdgeDatabase(tmp_path / "e.db")
    db.record_publish_intent("i", "c", "youtube", "INITIALIZING", "a" * 64)
    db.update_publish_intent_state("i", state)
    with pytest.raises(PublishStateConflict):
        db.record_publish_intent("i", "c", "youtube", "INITIALIZING", "a" * 64)
    assert db.get_publish_intent("i")["state"] == state


def test_308_without_range_restarts_from_zero(tmp_path):
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"a" * (yt.CHUNK_SIZE + 10))
    sent = []

    def put(request):
        sent.append(request.headers["content-range"])
        return httpx.Response(308) if len(sent) == 1 else (
            httpx.Response(308, headers={"Range": f"bytes=0-{yt.CHUNK_SIZE - 1}"}) if len(sent) == 2
            else httpx.Response(200, json={"id": "v"}))
    run(yt.upload_youtube_short(clip, "t", "x", approval_sha256=sha256_file(clip), client=client_for(yt_handler(put))))
    total = yt.CHUNK_SIZE + 10
    assert sent == [f"bytes 0-{yt.CHUNK_SIZE - 1}/{total}"] * 2 + [f"bytes {yt.CHUNK_SIZE}-{total - 1}/{total}"]


def test_stalled_upload_ends_as_unknown(tmp_path):
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"a" * 100)
    with pytest.raises(OutcomeUnknownError):
        run(yt.upload_youtube_short(clip, "t", "x", approval_sha256=sha256_file(clip),
                                    client=client_for(yt_handler(lambda r: httpx.Response(308)))))


def test_server_error_on_final_chunk_is_reconciled_in_place(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(yt.asyncio, "sleep", no_sleep)
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"a" * 100)

    def put(request):
        if request.headers["content-range"].startswith("bytes */"):
            return httpx.Response(200, json={"id": "ALREADY"})
        return httpx.Response(503)
    result = run(yt.upload_youtube_short(clip, "t", "x", approval_sha256=sha256_file(clip), client=client_for(yt_handler(put))))
    assert result["video_id"] == "ALREADY"


def test_reconcile_resolves_both_ways(pub, monkeypatch):
    db, ex, clip = pub
    for answer, expected in ((httpx.Response(200, json={"id": "FOUND"}), PublishState.PUBLISHED),
                             (httpx.Response(308), PublishState.APPROVED)):
        g = grant_for(clip, state="RECONCILE_REQUIRED")
        db.record_publish_intent(str(g.intent_id), "vid_c1", "youtube", "INITIALIZING", g.artifact_sha256)
        db.update_publish_intent_state(str(g.intent_id), "RECONCILE_REQUIRED",
                                       {"resumable_url": "https://u.example/s", "file_size": 1000})
        patch_client(monkeypatch, lambda r, a=answer: a)
        run(ex.execute_job(job_id(), 1, publish_spec(g, "reconcile"), publish_intents=[g]))
        from ytc_edge.executor import settle_publish_intents
        assert settle_publish_intents(db, [g])[0].state == expected
        monkeypatch.undo()
        monkeypatch.setattr("ytc_edge.backend_api.load_secret", {"youtube_token": "t"}.get)


def test_reconcile_on_a_machine_without_the_attempt_stays_unresolved(pub):
    db, ex, clip = pub
    g = grant_for(clip, state="RECONCILE_REQUIRED")
    with pytest.raises(JobExecutionError):
        run(ex.execute_job(job_id(), 1, publish_spec(g, "reconcile"), publish_intents=[g]))
    from ytc_edge.executor import settle_publish_intents
    assert settle_publish_intents(db, [g])[0].state == PublishState.RECONCILE_REQUIRED


def test_generic_token_only_serves_the_default_destination():
    from ytc_backends.publishing.tokens import access_token
    class S:
        def __init__(self, d):
            self.get = d.get
    assert run(access_token(S({"youtube_token": "t"}), "youtube", "default")) == "t"
    assert run(access_token(S({"youtube_token": "t"}), "youtube", "channel-9")) is None
    assert run(access_token(S({"youtube_token:channel-9": "u"}), "youtube", "channel-9")) == "u"


def test_tokens_never_appear_in_logs_or_urls(tmp_path, caplog):
    clip = tmp_path / "v.mp4"
    clip.write_bytes(b"0")
    urls = []

    def handler(request):
        urls.append(str(request.url) + request.content.decode("latin-1"))
        return httpx.Response(400, json={})
    with caplog.at_level(logging.INFO):
        for call in (upload_instagram_reel(clip, "EAAG-SECRET", "1", approval_sha256=sha256_file(clip), client=client_for(handler)),
                     upload_facebook_reel(clip, "EAAG-SECRET", "1", approval_sha256=sha256_file(clip), client=client_for(handler))):
            with pytest.raises(NotSentError):
                run(call)
    assert urls and "EAAG-SECRET" not in caplog.text + "".join(urls)


@pytest.mark.parametrize("line", ["Authorization: Bearer abc.def-ghi", "https://x/?access_token=SECRETVALUE&a=1",
                                  "x-goog-api-key: SECRETVALUE", "ya29.SECRETVALUE", "ytw1." + "a" * 32 + "." + "B" * 43])
def test_edge_log_redaction(line):
    out = logging_setup.redact(line)
    assert "SECRETVALUE" not in out and "abc.def-ghi" not in out and "BBBB" not in out


def test_quota_reservation_is_atomic(tmp_path):
    db = EdgeDatabase(tmp_path / "e.db")
    wins = []
    threads = [threading.Thread(target=lambda: wins.append(db.reserve_quota("youtube", 1600, "x", 8000))) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([w for w in wins if w is not None]) == 5 and db.get_daily_quota_points("youtube") == 8000


# ===================================================================== HTTP backend

def http_backend(handler, **kw):
    return HttpBackend("svc", ["exec.http.svc"], "http://192.168.1.9:9000/run", allow_private=True,
                       transport=httpx.MockTransport(handler), poll_interval_s=0.2, **kw)


def test_http_backend_payload_cannot_choose_the_url(tmp_path):
    with pytest.raises(ValueError):
        run(http_backend(lambda r: httpx.Response(200, json={})).run(
            step("a", "exec.http.svc", {"url": "http://169.254.169.254/", "payload": {}}), context(tmp_path)))


def test_http_backend_poll_and_download(tmp_path):
    video = make_video(tmp_path / "src.mp4").read_bytes()
    polls = []

    def handler(request):
        if request.url.path == "/run":
            return httpx.Response(200, json={"id": "j/1"})
        if request.url.path.startswith("/status"):
            polls.append(request.url.raw_path)
            return httpx.Response(200, json={"status": "done" if len(polls) > 1 else "running", "out": "http://192.168.1.9:9000/f"})
        return httpx.Response(200, content=video)
    backend = http_backend(handler, poll_url="http://192.168.1.9:9000/status/{id}", result_field="out", output="r_c1.mp4")
    result = run(backend.run(step("a", "exec.http.svc"), context(tmp_path / "w")))
    assert result.status == "completed" and Path(result.outputs["output_0"]).read_bytes() == video
    assert polls[0] == b"/status/j%2F1"


def test_http_backend_cancellation_is_prompt_and_honest(tmp_path):
    ctx = context(tmp_path)

    async def scenario():
        task = asyncio.create_task(http_backend(
            lambda r: httpx.Response(200, json={"id": "1", "status": "running"}),
            poll_url="http://192.168.1.9:9000/s/{id}").run(step("a", "exec.http.svc"), ctx))
        await asyncio.sleep(0.5)
        ctx.cancelled.set()
        return await asyncio.wait_for(task, 2)
    assert run(scenario()).status == "cancelled"


def test_http_result_from_another_origin_is_refused(tmp_path):
    backend = http_backend(lambda r: httpx.Response(200, json={"out": "http://10.0.0.1/secret"}), result_field="out", output="x.bin")
    with pytest.raises(ValueError):
        run(backend.run(step("a", "exec.http.svc"), context(tmp_path)))


# ===================================================================== SSRF, realtime, reframe

@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "2002:7f00:1::", "::127.0.0.1", "fec0::1",
                                "::ffff:169.254.169.254", "100.100.100.200", "0.0.0.0", "fe80::1"])
def test_ssrf_blocked_addresses(ip):
    assert is_ip_blocked(parse_ip(ip))


@pytest.mark.parametrize("host", ["0x7f000001", "0177.0.0.1", "127.1", "localhost", "2130706433"])
def test_ssrf_blocked_spellings(host):
    with pytest.raises(SSRFError):
        resolve_and_validate_host(host)


def test_ssrf_transport_pins_the_validated_address_and_checks_redirects(monkeypatch):
    import ytc_edge.ssrf as m
    seen = []

    async def fake(self, request):
        seen.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx.Response(302, headers={"location": "/next" if len(seen) == 1 else "http://127.0.0.1/x"})
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake)
    real = m.resolve_and_validate_host
    monkeypatch.setattr(m, "resolve_and_validate_host", lambda h: ["93.184.216.34"] if h == "example.com" else real(h))
    with pytest.raises(SSRFError):
        run(m.create_safe_client().get("https://example.com/a"))
    assert seen == [("93.184.216.34", "example.com", "example.com")] * 2


def test_realtime_joins_with_filter_and_token_and_wakes():
    joins, wakes, refreshed = [], [], []

    async def server(ws):
        joins.append((ws.request.path, json.loads(await ws.recv())))
        await ws.send(json.dumps({"topic": joins[-1][1]["topic"], "event": "phx_reply", "ref": joins[-1][1]["ref"],
                                  "payload": {"status": "ok", "response": {}}}))
        await ws.send(json.dumps({"topic": joins[-1][1]["topic"], "event": "postgres_changes", "payload": {}, "ref": None}))
        async for raw in ws:
            message = json.loads(raw)
            if message["event"] == "access_token":
                refreshed.append(message["payload"]["access_token"])

    async def scenario():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            grant = RealtimeGrant(url=f"ws://127.0.0.1:{port}/realtime/v1/websocket", access_token="JWT1", apikey="ANON",
                                  expires_at="2026-11-25T00:00:00Z", topic="realtime:jobs", filter="workspace_id=eq.W")
            client = RealtimeClient(lambda: wakes.append(1))
            task = asyncio.create_task(client.run())
            await asyncio.sleep(0.1)
            assert not client.connected  # no grant yet
            client.update_grant(grant)
            await until(lambda: client.connected and len(wakes) >= 2)
            client.update_grant(grant.model_copy(update={"access_token": "JWT2"}))
            await until(lambda: refreshed == ["JWT2"])
            client.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not client.connected
    run(scenario())
    path, join = joins[0]
    assert "apikey=ANON" in path and "vsn=1.0.0" in path and "JWT1" not in path
    assert join["payload"]["access_token"] == "JWT1"
    assert join["payload"]["config"]["postgres_changes"][0]["filter"] == "workspace_id=eq.W"


def test_realtime_refused_join_is_not_connected():
    async def server(ws):
        join = json.loads(await ws.recv())
        await ws.send(json.dumps({"topic": join["topic"], "event": "phx_reply", "ref": join["ref"], "payload": {"status": "error"}}))
        await asyncio.sleep(1)

    async def scenario():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            client = RealtimeClient(lambda: pytest.fail("must not wake"), RealtimeGrant(
                url=f"ws://127.0.0.1:{port}/x", access_token="J", apikey="A", expires_at="2026-11-25T00:00:00Z", topic="t", filter="f"))
            task = asyncio.create_task(client.run())
            await asyncio.sleep(0.5)
            assert not client.connected
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    run(scenario())


def _detections(*spans):
    out, t = [], 0.0
    for center, seconds in spans:
        for _ in range(int(seconds * 4)):
            out.append({"t": t, "faces": [{"box": [center - 50, 300, 100, 100], "score": 1}]})
            t += 0.25
    return out


def _crop_at(result, t):
    path = result["trajectory"]
    prev = path[0]
    for point in path:
        if point["t"] > t:
            span = point["t"] - prev["t"]
            return prev["crop_x"] + (point["crop_x"] - prev["crop_x"]) * ((t - prev["t"]) / span if span else 0)
        prev = point
    return prev["crop_x"]


def test_reframe_follows_the_speaker():
    result = compute_smart_crop_9x16(1920, 1080, _detections((200, 3), (1700, 3)))
    for t, center in ((1.0, 200), (5.0, 1700)):
        assert _crop_at(result, t) <= center <= _crop_at(result, t) + result["crop_w"]
    assert "clip(" in result["filter"]


def test_reframe_ignores_jitter_and_single_frame_outliers():
    jitter = [{"t": i * 0.25, "faces": [{"box": [900 + (i % 2) * 20, 0, 100, 100], "score": 1}]} for i in range(20)]
    assert "clip(" not in compute_smart_crop_9x16(1920, 1080, jitter)["filter"]
    blip = _detections((900, 2)) + [{"t": 2.0, "faces": [{"box": [100, 0, 100, 100], "score": 1}]}]
    blip += [{"t": 2.25 + i * 0.25, "faces": [{"box": [850, 0, 100, 100], "score": 1}]} for i in range(8)]
    assert len({p["crop_x"] for p in compute_smart_crop_9x16(1920, 1080, blip)["trajectory"]}) == 1


def test_moving_crop_really_renders(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    make_video(media / "v.mp4", seconds=4, size="1280x720", audio=True)
    crop = compute_smart_crop_9x16(1280, 720, _detections((150, 2), (1100, 2)))
    _, ex = make_executor(tmp_path, FFmpegBackend())
    out = run(ex.execute_job(job_id(), 1, spec(
        step("r", "render.h264.libx264", {"video_path": "@source", "crop_filter": crop["filter"], "output_name": "v_c1.mp4"}),
        source=SourceSpec(kind="local_ref", uri="v.mp4"))))
    assert (out[0].width, out[0].height) == (1080, 1920) and out[0].duration_s == pytest.approx(4, abs=0.2)


@pytest.mark.parametrize("layout", ["layout.interview", "layout.reaction"])
def test_layout_filtergraphs_really_render(tmp_path, layout):
    from ytc_backends.layouts import LayoutsBackend
    media = tmp_path / "media"
    media.mkdir()
    make_video(media / "v.mp4", size="1920x1080", audio=True)
    _, ex = make_executor(tmp_path, LayoutsBackend(), FFmpegBackend())
    render = {"video_path": "@source", "filter_complex": "@steps.l.outputs.filter_complex", "output_name": "v_c1.mp4"}
    if layout == "layout.reaction":
        render["secondary_path"] = "@source"
    out = run(ex.execute_job(job_id(), 1, spec(
        step("l", layout), step("r", "render.h264.libx264", render, deps=["l"]),
        source=SourceSpec(kind="local_ref", uri="v.mp4"))))
    assert (out[0].width, out[0].height) == (1080, 1920)


def test_transcript_text_cannot_inject_ass_overrides():
    from ytc_backends.captions.ass import build_ass_karaoke_script
    script = build_ass_karaoke_script([{"start": 0, "end": 1, "text": "{\\pos(0,0)}hi\nDialogue: 0,evil"}])
    events = script.split("[Events]")[1]
    assert "{\\pos" not in events and events.count("Dialogue:") == 2 and len(events.strip().splitlines()) == 2


# ===================================================================== whisper VRAM proof

class _Proc:
    def __init__(self, out=""):
        self.stdout = out


@pytest.mark.parametrize("after,ok", [([600, 600], True), ([2500, 2400, 650], True), ([2500] * 30, False)])
def test_whisper_proves_vram_returned_to_baseline(tmp_path, monkeypatch, after, ok):
    from ytc_backends.whisper import backend as w
    readings = iter([600, *after])
    ctx = context(tmp_path)
    (ctx.workdir / "a.wav").write_bytes(b"x")

    async def fake(argv, timeout=None, env=None):
        if argv[0] == "nvidia-smi":
            return _Proc(f"{next(readings)}\n")
        Path(argv[argv.index("--output") + 1]).write_text('{"segments": [], "language": "en"}')
        return _Proc()

    async def no_sleep(_):
        return None
    ctx.run_subprocess = fake
    monkeypatch.setattr(w.shutil, "which", lambda n: n)
    monkeypatch.setattr(w.asyncio, "sleep", no_sleep)
    result = run(w.WhisperBackend().run(step("a", "asr.whisper.cuda", {"audio_path": "a.wav"}), ctx))
    assert (result.status == "completed") is ok
    if not ok:
        assert result.error_code == "VRAM_NOT_RELEASED"


def test_cancelled_execution_raises_job_cancelled(tmp_path):
    _, ex = make_executor(tmp_path, script_backend(tmp_path, "a", "print(1)"))
    event = asyncio.Event()
    event.set()
    with pytest.raises(JobCancelled):
        run(ex.execute_job(job_id(), 1, spec(step("a", "exec.command.a")), cancelled_event=event))


# ------------------------------------------------------------------ process trees and approval

#: Parent starts a grandchild that inherits its pipes, reports its pid, then waits or exits.
_SPAWN_TREE = (
    "import subprocess, sys, time\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(g.pid))\n"
    "time.sleep(float(sys.argv[2]))\n"
)


def _assert_dead(pid: int) -> None:
    import psutil

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return
        time.sleep(0.05)
    psutil.Process(pid).kill()
    pytest.fail("a grandchild outlived the step")


@pytest.mark.parametrize("parent_lives_s", [60, 0], ids=["parent-running", "parent-already-exited"])
def test_deadline_kills_the_whole_process_tree(tmp_path, parent_lives_s):
    """A grandchild must not survive (or hold the step open) even if its parent is already gone."""
    import subprocess

    from ytc_edge.procs import run_process

    pid_file = tmp_path / "pid"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        asyncio.run(run_process([sys.executable, "-c", _SPAWN_TREE, str(pid_file), str(parent_lives_s)],
                                timeout=4, cwd=tmp_path))
    assert time.monotonic() - started < 20
    _assert_dead(int(pid_file.read_text()))


def test_cancel_kills_the_whole_process_tree(tmp_path):
    from ytc_edge.procs import ProcessCancelled, run_process

    pid_file = tmp_path / "pid"

    async def scenario():
        cancelled = asyncio.Event()
        run = asyncio.create_task(run_process([sys.executable, "-c", _SPAWN_TREE, str(pid_file), "60"],
                                              timeout=50, cwd=tmp_path, cancelled=cancelled))
        while not (pid_file.exists() and pid_file.read_text()):
            await asyncio.sleep(0.05)
        cancelled.set()
        with pytest.raises(ProcessCancelled):
            await run

    asyncio.run(scenario())
    _assert_dead(int(pid_file.read_text()))


@pytest.mark.parametrize("missing", [None, ""])
def test_publishing_without_an_approval_hash_is_refused(tmp_path, missing):
    from ytc_backends.publishing.common import ApprovalHashMismatchError, verify_approval

    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"x")
    with pytest.raises(ApprovalHashMismatchError, match="MANDATORY_APPROVAL_REQUIRED"):
        verify_approval(clip, missing)
