"""
The render worker behind ``--compute remote``.

The end-to-end tests start the real worker under uvicorn and drive it with the real
``RemoteComputeProvider`` and ``RenderStage``, so the client, the wire format and the
server are checked together. Only the renderer is replaced, except in the FFmpeg test.
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn
from fastapi.testclient import TestClient

from src.yt_clipping.contracts.models import HighlightCandidate, RenderedClip, RenderProfile, ScoreBreakdown
from src.yt_clipping.orchestration.compute import LocalComputeProvider, RemoteComputeProvider
from src.yt_clipping.orchestration.compute.worker_server import create_app, path_within
from src.yt_clipping.orchestration.job_plan import JobPlan
from src.yt_clipping.orchestration.stages import RenderStage

KEY = "k" * 32
WRONG = "wrong-key-wrong-key-wrong-key-00"


def candidate(**overrides):
    values = dict(candidate_id="cand_1", video_id="vid00000001", start_seconds=0.5, end_seconds=2.5,
                  duration_seconds=2.0, score=80.0, breakdown=ScoreBreakdown(), hook_title="Hook")
    values.update(overrides)
    return HighlightCandidate(**values)


class FileRenderer:
    """Writes a real file where the renderer would, so hashes and sizes are genuine."""

    def __init__(self, out_override=None, delay=0.0):
        self.out_override = out_override
        self.delay = delay
        self.calls = 0

    def render_clip(self, source_path, candidate, profile, output_dir, transcript=None, **kwargs):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        folder = self.out_override or output_dir
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{candidate.candidate_id}.mp4")
        data = b"rendered-by-worker" * 100
        with open(path, "wb") as handle:
            handle.write(data)
        return RenderedClip(clip_id=f"clip-{candidate.candidate_id}", job_id="job-1",
                            candidate_id=candidate.candidate_id, file_path=path,
                            file_hash=hashlib.sha256(data).hexdigest(), duration_seconds=candidate.duration_seconds,
                            width=profile.width, height=profile.height, manifest_path="",
                            rendered_at="2026-12-22T00:00:00+00:00")


@pytest.fixture
def shared(tmp_path):
    root = tmp_path / "shared"
    (root / "out").mkdir(parents=True)
    source = root / "source.mp4"
    source.write_bytes(b"source")
    return root, source


def plan_for(source, out_dir, profile=None):
    return JobPlan.build_from_candidate(candidate=candidate(), source_path=str(source), output_dir=str(out_dir),
                                        profile=profile)


def make_app(root, renderer=None):
    renderer = renderer or FileRenderer()
    if renderer == "real":
        return create_app(KEY, [str(root)]), None
    return create_app(KEY, [str(root)], provider_factory=lambda: LocalComputeProvider(renderer=renderer)), renderer


def post(c, plan, key=KEY):
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    return c.post("/api/v1/compute/render", content=plan.to_json(), headers=headers)


@contextmanager
def serving(app):
    """Run ``app`` under real uvicorn on a free local port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "worker did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


# ---------------------------------------------------------------- refusing to start unsafely


@pytest.mark.parametrize("key", ["", "short"])
def test_worker_refuses_to_start_without_a_strong_key(tmp_path, key):
    with pytest.raises(ValueError):
        create_app(key, [str(tmp_path)])


def test_worker_refuses_to_start_without_existing_roots(tmp_path):
    with pytest.raises(ValueError):
        create_app(KEY, [])
    with pytest.raises(ValueError):
        create_app(KEY, [str(tmp_path / "missing")])


# ---------------------------------------------------------------- request checks


@pytest.mark.parametrize("key", [None, "", WRONG])
def test_render_needs_the_key(shared, key):
    root, source = shared
    app, renderer = make_app(root)
    resp = post(TestClient(app), plan_for(source, root / "out"), key=key)
    assert resp.status_code == 401
    assert renderer.calls == 0


def test_health_needs_the_key(shared):
    app, _ = make_app(shared[0])
    assert TestClient(app).get("/health").status_code == 401


def test_paths_outside_the_shared_roots_are_refused(shared, tmp_path):
    root, source = shared
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.mp4").write_bytes(b"x")
    app, renderer = make_app(root)
    c = TestClient(app)

    assert post(c, plan_for(outside / "secret.mp4", root / "out")).status_code == 403
    assert post(c, plan_for(source, outside)).status_code == 403
    # A path that climbs out with .. is judged by where it lands.
    assert post(c, plan_for(source, str(root / "out") + "/../../elsewhere")).status_code == 403
    assert renderer.calls == 0


def test_a_missing_source_is_reported(shared):
    root, _ = shared
    app, renderer = make_app(root)
    resp = post(TestClient(app), plan_for(root / "nope.mp4", root / "out"))
    assert resp.status_code == 404 and resp.json()["error_code"] == "SOURCE_NOT_FOUND"
    assert renderer.calls == 0


def test_a_malformed_or_future_plan_is_refused(shared):
    root, source = shared
    app, renderer = make_app(root)
    c = TestClient(app)
    auth = {"Authorization": f"Bearer {KEY}"}
    assert c.post("/api/v1/compute/render", content=b"{not json", headers=auth).status_code == 400
    for body in (b"[]", b"42", b"null", b'"plan"'):
        assert c.post("/api/v1/compute/render", content=body, headers=auth).status_code == 400, body
    future = plan_for(source, root / "out").to_dict()
    future["schema_version"] = "9.0.0"
    assert c.post("/api/v1/compute/render", content=json.dumps(future), headers=auth).status_code == 400
    assert renderer.calls == 0


def test_a_renderer_that_writes_outside_the_roots_is_not_believed(shared, tmp_path):
    root, source = shared
    app, _ = make_app(root, FileRenderer(out_override=str(tmp_path / "escaped")))
    resp = post(TestClient(app), plan_for(source, root / "out"))
    assert resp.status_code == 500 and resp.json()["error_code"] == "OUTPUT_OUTSIDE_ROOTS"


def test_path_within_handles_prefix_lookalikes(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data-evil").mkdir()
    assert path_within(str(tmp_path / "data" / "a.mp4"), [str(tmp_path / "data")])
    assert not path_within(str(tmp_path / "data-evil" / "a.mp4"), [str(tmp_path / "data")])
    assert not path_within("", [str(tmp_path)])


def test_one_render_at_a_time(shared):
    root, source = shared
    app, renderer = make_app(root, FileRenderer(delay=1.0))
    c = TestClient(app)
    codes = []

    def go():
        codes.append(post(c, plan_for(source, root / "out")).status_code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
        time.sleep(0.3)
    for t in threads:
        t.join()
    assert sorted(codes) == [200, 503]
    assert renderer.calls == 1


# ---------------------------------------------------------------- over the wire


def test_remote_provider_renders_through_the_worker(shared):
    root, source = shared
    app, renderer = make_app(root)
    with serving(app) as url:
        result = RenderStage(compute_provider=RemoteComputeProvider(endpoint_url=url, api_key=KEY)).execute(
            plan_for(source, root / "out"))

    assert result.success, result.error_message
    assert result.provider_name == "remote"
    with open(result.output_path, "rb") as handle:
        assert hashlib.sha256(handle.read()).hexdigest() == result.file_hash
    clip = result.to_rendered_clip()
    assert (clip.candidate_id, clip.rendered_at) == ("cand_1", "2026-12-22T00:00:00+00:00")
    assert renderer.calls == 1


def test_remote_health_and_wrong_key(shared):
    root, source = shared
    app, renderer = make_app(root)
    with serving(app) as url:
        health = RemoteComputeProvider(endpoint_url=url, api_key=KEY).probe_health()
        bad = RemoteComputeProvider(endpoint_url=url, api_key=WRONG)
        bad_health = bad.probe_health()
        bad_render = bad.execute_render(plan_for(source, root / "out"))

    assert health.available, health.details
    assert health.details["remote_data"]["busy"] is False
    assert bad_health.available is False
    assert bad_render.success is False and "401" in bad_render.error_message
    assert renderer.calls == 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                    reason="ffmpeg not installed")
def test_worker_renders_a_real_clip_with_ffmpeg(shared):
    root, _ = shared
    source = root / "real.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "4",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source)],
                   check=True, capture_output=True)
    profile = RenderProfile(width=360, height=640, burn_subtitles=False, enable_pacing_polish=False)
    app, _ = make_app(root, "real")
    with serving(app) as url:
        provider = RemoteComputeProvider(endpoint_url=url, api_key=KEY, timeout_seconds=240)
        result = RenderStage(compute_provider=provider).execute(plan_for(source, root / "out", profile))

    assert result.success, result.error_message
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height", "-of", "csv=p=0", result.output_path],
                           capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == "360,640"
