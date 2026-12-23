"""Gating tests: real edge SyncLoop <-> real cloud over HTTP <-> real PostgreSQL.

If any event the edge emits violates the wire contract, or the two sides disagree about
fencing, retries or publishing, these tests fail.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cloud_api.app.main import create_app
from cloud_api.app.ratelimit import Limiters, TokenBucketLimiter
from ytc_backends.publishing.backend import SocialPublishBackend
from ytc_cloud_testkit import WorkerIdentity, make_settings, user_jwt
from ytc_edge.sync import SyncLoop
from ytc_edge_testkit import make_executor, script_backend, until, video_backend


@pytest.fixture
def base(pg_dsn):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    # These tests sync far faster than any real node; rate limits have their own tests.
    limiters = Limiters.default()
    limiters.device_sync = TokenBucketLimiter(1000, 1000)
    server = uvicorn.Server(uvicorn.Config(create_app(make_settings(pg_dsn), limiters=limiters), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)


def auth(user):
    return {"Authorization": "Bearer " + user_jwt(user)}


def pair(base, world, name="EDGE") -> WorkerIdentity:
    worker = WorkerIdentity.generate(name)
    code = httpx.post(base + "/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)},
                      headers=auth(world.owner_id)).json()["pairing_code"]
    resp = httpx.post(base + "/api/v1/worker/pair", json=worker.pair_request(code))
    assert resp.status_code == 201, resp.text
    worker.accept(resp.json())
    return worker


def edge(base, worker, tmp_path, *backends):
    db, executor = make_executor(tmp_path, *backends)
    return db, SyncLoop(base, worker.device_id, worker.token, db, executor.router, executor)


def create_job(base, world, steps, **kw) -> uuid.UUID:
    resp = httpx.post(base + "/api/v1/jobs", headers=auth(world.editor_id),
                      json={"workspace_id": str(world.workspace_id), "payload": {"steps": steps}, **kw})
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["job_id"])


def row(db, job):
    return db.fetchrow("SELECT * FROM public.jobs WHERE id = $1", job)


async def work(loop, rounds=1):
    """Sync, run whatever was claimed to completion, sync the outcome."""
    async with httpx.AsyncClient(timeout=30) as client:
        for _ in range(rounds):
            await loop._perform_sync(client)
            await until(lambda: not loop._runs, 60)
        await loop._perform_sync(client)


def render_step(clip="dQw4w9WgXcQ_c1"):
    return {"id": "r", "capability": "exec.command.render", "inputs": {"params": {"clip_id": clip}}}


def test_job_reaches_succeeded_in_the_cloud(base, db, world, tmp_path):
    local, loop = edge(base, pair(base, world), tmp_path, video_backend())
    job = create_job(base, world, [render_step()])
    asyncio.run(work(loop))
    final = row(db, job)
    assert (final["state"], final["stage"], final["progress_percent"]) == ("SUCCEEDED", "COMPLETED", 100)
    artifact = final["result"]["artifacts"][0]
    assert (artifact["clip_id"], artifact["width"], artifact["height"]) == ("dQw4w9WgXcQ_c1", 320, 240)
    assert artifact["sha256"] == local.get_job_artifacts(str(job))[0]["sha256"]
    assert local.fetch_unacked_events() == [] and local.get_quarantined_events() == []


def test_progress_of_a_retried_job_is_visible(base, db, world, tmp_path):
    flag, gate = tmp_path / "second", tmp_path / "gate"
    flaky = script_backend(tmp_path, "flaky", f"import os,sys,time\nif not os.path.exists(r'{flag}'):\n open(r'{flag}','w').close();sys.exit(1)\n"
                                              f"while not os.path.exists(r'{gate}'): time.sleep(.05)\n")
    _, loop = edge(base, pair(base, world), tmp_path, flaky)
    job = create_job(base, world, [{"id": "a", "capability": "exec.command.flaky"}])
    asyncio.run(work(loop))
    assert row(db, job)["state"] == "RETRY_WAIT"
    db.execute("UPDATE public.jobs SET available_at = now() WHERE id = $1", job)

    async def second_attempt():
        async with httpx.AsyncClient(timeout=30) as client:
            await loop._perform_sync(client)
            await until(lambda: bool(loop._runs))
            await asyncio.sleep(0.5)
            await loop._perform_sync(client)
            running = dict(await asyncio.to_thread(row, db, job))
            gate.touch()
            await until(lambda: not loop._runs)
            await loop._perform_sync(client)
            return running
    running = asyncio.run(second_attempt())
    assert running["state"] == "RUNNING" and running["fence_seq"] == 2 and running["stage"] == "RENDERING"
    assert row(db, job)["state"] == "SUCCEEDED"


def test_user_cancel_stops_the_process_and_frees_the_lease(base, db, world, tmp_path):
    slow = script_backend(tmp_path, "slow", "import sys,time;open(sys.argv[1]+'/up','w').close();time.sleep(60)")
    _, loop = edge(base, pair(base, world), tmp_path, slow)
    job = create_job(base, world, [{"id": "a", "capability": "exec.command.slow"}])

    async def scenario():
        async with httpx.AsyncClient(timeout=30) as client:
            await loop._perform_sync(client)
            await until((tmp_path / "work" / str(job) / "up").exists)
            resp = await client.post(f"{base}/api/v1/jobs/{job}/cancel", headers=auth(world.editor_id))
            assert resp.json()["status"] == "cancel_requested"
            await loop._perform_sync(client)
            await until(lambda: not loop._runs, 10)
            await loop._perform_sync(client)
    asyncio.run(scenario())
    assert row(db, job)["state"] == "CANCELED" and row(db, job)["lease_device_id"] is None
    again = httpx.post(f"{base}/api/v1/jobs/{job}/cancel", headers=auth(world.editor_id))
    assert again.status_code == 409


def test_lost_response_does_not_lose_or_duplicate_the_claim(base, db, world, tmp_path):
    _, loop = edge(base, pair(base, world), tmp_path, video_backend())
    job, other = create_job(base, world, [render_step()]), create_job(base, world, [render_step("dQw4w9WgXcQ_c2")])

    class DropFirst(httpx.AsyncHTTPTransport):
        dropped = False

        async def handle_async_request(self, request):
            resp = await super().handle_async_request(request)
            if not self.dropped:
                self.dropped = True
                await resp.aread()
                raise httpx.ReadTimeout("response lost")
            return resp

    async def scenario():
        async with httpx.AsyncClient(transport=DropFirst(), timeout=30) as client:
            with pytest.raises(httpx.ReadTimeout):
                await loop._perform_sync(client)
            await loop._perform_sync(client)
            assert list(loop._active_leases) == [job]
            await until(lambda: not loop._runs, 60)
            loop.get_capacity = lambda: type(SyncLoop.get_capacity(loop))(heavy_slots_free=0, free_disk_gb=1)
            await loop._perform_sync(client)
    asyncio.run(scenario())
    assert row(db, job)["state"] == "SUCCEEDED" and row(db, job)["fence_seq"] == 1
    assert row(db, other)["state"] == "QUEUED"


def test_two_edges_split_brain(base, db, world, tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    slow = script_backend(tmp_path, "task", "import sys,time,os;open(sys.argv[1]+'/up','w').close();time.sleep(60 if 'work' in sys.argv[1] and os.sep+'a'+os.sep in sys.argv[1] else 0)")
    _, loop_a = edge(base, pair(base, world, "A"), tmp_path / "a", slow)
    db_b, loop_b = edge(base, pair(base, world, "B"), tmp_path / "b", slow)
    job = create_job(base, world, [{"id": "a", "capability": "exec.command.task"}])

    async def scenario():
        async with httpx.AsyncClient(timeout=30) as client:
            await loop_a._perform_sync(client)
            await until((tmp_path / "a" / "work" / str(job) / "up").exists)
            await asyncio.to_thread(
                db.execute, "UPDATE public.jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", job)
            await loop_b._perform_sync(client)
            await until(lambda: not loop_b._runs)
            await loop_a._perform_sync(client)  # A learns it was fenced out
            await until(lambda: not loop_a._runs, 10)
            await loop_b._perform_sync(client)
            await loop_a._perform_sync(client)
    asyncio.run(scenario())
    final = row(db, job)
    assert final["state"] == "SUCCEEDED" and final["fence_seq"] == 2
    leases = db.fetch("SELECT fence_seq, release_reason FROM public.job_leases WHERE job_id = $1 ORDER BY 1", job)
    assert [(r["fence_seq"], r["release_reason"]) for r in leases] == [(1, "EXPIRED"), (2, "SUCCEEDED")]


# ------------------------------------------------------------------------------ publishing, end to end

@pytest.fixture
def studio(base, db, world, tmp_path, monkeypatch):
    """A paired edge with one really rendered clip and a stored YouTube token."""
    monkeypatch.setattr("ytc_edge.backend_api.load_secret", {"youtube_token": "local-token"}.get)
    local, loop = edge(base, pair(base, world), tmp_path, video_backend(), SocialPublishBackend())
    create_job(base, world, [render_step()])
    asyncio.run(work(loop))
    with local._connect() as conn:
        sha = conn.execute("SELECT sha256 FROM artifacts").fetchone()["sha256"]
    return base, db, world, local, loop, sha


def make_intent(base, world, **kw):
    resp = httpx.post(base + "/api/v1/clips/dQw4w9WgXcQ_c1/intents", headers=auth(world.editor_id), json={
        "workspace_id": str(world.workspace_id), "platform": "youtube", "destination_ref": "default",
        "metadata": {"title": "My clip", "privacy": "public"}, **kw})
    assert resp.status_code == 201, resp.text
    return resp.json()


def approve(base, world, intent, sha):
    resp = httpx.post(base + "/api/v1/clips/dQw4w9WgXcQ_c1/approve", headers=auth(world.editor_id), json={
        "intent_id": intent["intent_id"], "artifact_sha256": sha, "metadata_hash": intent["metadata_hash"]})
    assert resp.status_code == 200, resp.text


def publish_job(base, world, intent, verb="publish"):
    inputs = {"intent_id": intent["intent_id"], "title": "My clip", "privacy": "public"}
    return create_job(base, world, [{"id": "p", "capability": f"{verb}.youtube", "inputs": inputs}],
                      job_type="PUBLISH" if verb == "publish" else "RECONCILE")


def intent_row(db, intent):
    return db.fetchrow("SELECT * FROM public.publish_intents WHERE id = $1", uuid.UUID(intent["intent_id"]))


def fake_youtube(monkeypatch, put):
    """Replace only YouTube; the edge keeps talking to the real cloud."""
    import ytc_backends.publishing.youtube as yt
    calls = []
    real = httpx.AsyncClient

    def handler(request):
        calls.append(request)
        if "uploadType" in str(request.url):
            assert request.headers["authorization"] == "Bearer local-token"
            return httpx.Response(200, headers={"Location": "https://u.example/session"})
        return put(request)

    class Shim:
        AsyncClient = staticmethod(lambda **k: real(transport=httpx.MockTransport(handler)))

        def __getattr__(self, name):
            return getattr(httpx, name)
    import ytc_backends.publishing.backend as pb
    monkeypatch.setattr(yt, "httpx", Shim())
    monkeypatch.setattr(pb, "httpx", Shim())
    return calls


def test_approved_clip_is_published_once(studio, monkeypatch):
    base, db, world, local, loop, sha = studio
    calls = fake_youtube(monkeypatch, lambda r: httpx.Response(200, json={"id": "YT123"}))
    intent = make_intent(base, world)
    approve(base, world, intent, sha)
    job = publish_job(base, world, intent)
    asyncio.run(work(loop))
    assert row(db, job)["state"] == "SUCCEEDED"
    final = intent_row(db, intent)
    assert (final["state"], final["provider_video_id"]) == ("PUBLISHED", "YT123")
    uploads = len(calls)
    second = publish_job(base, world, intent)  # a second job for the same intent must not post again
    asyncio.run(work(loop))
    assert row(db, second)["state"] == "BLOCKED_POLICY" and len(calls) == uploads


def test_unapproved_clip_is_never_published(studio, monkeypatch):
    base, db, world, local, loop, sha = studio
    calls = fake_youtube(monkeypatch, lambda r: httpx.Response(200, json={"id": "X"}))
    intent = make_intent(base, world)
    job = publish_job(base, world, intent)
    asyncio.run(work(loop))
    final = row(db, job)
    assert final["state"] == "BLOCKED_POLICY" and final["error"]["code"] == "APPROVAL_REQUIRED"
    assert calls == [] and intent_row(db, intent)["state"] == "REVIEW_REQUIRED"


def test_ambiguous_publish_is_reconciled_not_repeated(studio, monkeypatch):
    base, db, world, local, loop, sha = studio

    def put(request):
        if request.headers["content-range"].startswith("bytes */"):
            return httpx.Response(200, json={"id": "WAS_LIVE"})
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
    calls = fake_youtube(monkeypatch, put)
    intent = make_intent(base, world)
    approve(base, world, intent, sha)
    job = publish_job(base, world, intent)
    asyncio.run(work(loop))
    assert row(db, job)["state"] == "BLOCKED_POLICY" and row(db, job)["error"]["code"] == "OUTCOME_UNKNOWN"
    assert intent_row(db, intent)["state"] == "RECONCILE_REQUIRED"

    retry = publish_job(base, world, intent)  # a human queues it again anyway
    asyncio.run(work(loop))
    assert row(db, retry)["state"] == "BLOCKED_POLICY"
    assert len([c for c in calls if "uploadType" in str(c.url)]) == 1

    reconcile = publish_job(base, world, intent, "reconcile")
    asyncio.run(work(loop))
    assert row(db, reconcile)["state"] == "SUCCEEDED"
    assert (intent_row(db, intent)["state"], intent_row(db, intent)["provider_video_id"]) == ("PUBLISHED", "WAS_LIVE")
    assert len([c for c in calls if "uploadType" in str(c.url)]) == 1


def test_edge_dying_mid_publish_forces_reconciliation(studio):
    base, db, world, local, loop, sha = studio
    intent = make_intent(base, world)
    approve(base, world, intent, sha)
    job = publish_job(base, world, intent)

    async def claim_only():
        loop._claim_received = lambda j: None  # the edge crashes right after the claim
        async with httpx.AsyncClient() as client:
            await loop._perform_sync(client)
    asyncio.run(claim_only())
    assert intent_row(db, intent)["state"] == "PUBLISHING"
    db.execute("UPDATE public.jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", job)
    db.fetch("SELECT * FROM public.ytc_reap_expired_leases($1)", world.workspace_id)
    assert intent_row(db, intent)["state"] == "RECONCILE_REQUIRED"


def test_failure_before_sending_returns_the_intent_to_approved(studio, monkeypatch):
    base, db, world, local, loop, sha = studio
    import ytc_backends.publishing.youtube as yt

    fake_youtube(monkeypatch, lambda r: pytest.fail("no bytes may be sent"))
    monkeypatch.setattr(yt, "UPLOAD_INIT_URL", "https://init.example/fail")
    monkeypatch.setattr(type(yt.httpx), "AsyncClient", staticmethod(
        lambda **k: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))))
    intent = make_intent(base, world)
    approve(base, world, intent, sha)
    job = publish_job(base, world, intent)
    asyncio.run(work(loop))
    assert row(db, job)["state"] == "RETRY_WAIT" and intent_row(db, intent)["state"] == "APPROVED"


# ------------------------------------------------------------------------------ previews, end to end

def test_proxy_is_rendered_uploaded_and_verified(pg_dsn, db, world, tmp_path):
    from cloud_api.app.storage import SupabaseStorage
    from ytc_backends.ffmpeg import FFmpegBackend
    from ytc_cloud_testkit import SERVICE_KEY, SUPABASE_URL, StorageRecorder
    from ytc_edge.backends.preview_upload import PreviewUploadBackend

    recorder = StorageRecorder()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    app = create_app(make_settings(pg_dsn), storage=SupabaseStorage(SUPABASE_URL, SERVICE_KEY, transport=httpx.MockTransport(recorder.handler)))
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    puts = []

    class ToStorageOrApi(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            if request.url.host == "supabase.test":
                assert "x-worker-token" not in request.headers  # the device token never goes to storage
                puts.append(request)
                recorder.objects[request.url.path.split("/previews/", 1)[1]] = len(request.content)
                return httpx.Response(200)
            return await super().handle_async_request(request)

    try:
        worker = pair(base, world)
        uploader = PreviewUploadBackend(base, worker.token, transport=ToStorageOrApi())
        _, loop = edge(base, worker, tmp_path, video_backend(), FFmpegBackend(), uploader)
        job = create_job(base, world, [
            render_step(),
            {"id": "p", "capability": "media.proxy720", "depends_on": ["r"], "inputs": {"video_path": "@steps.r.outputs.output_0"}},
            {"id": "u", "capability": "preview.upload", "depends_on": ["p"], "inputs": {
                "clip_id": "dQw4w9WgXcQ_c1", "proxy_path": "@steps.p.outputs.proxy_path", "poster_path": "@steps.p.outputs.poster_path"}}])
        asyncio.run(work(loop))
        assert row(db, job)["state"] == "SUCCEEDED", row(db, job)["error"]
        previews = db.fetch("SELECT kind, status, width, height, byte_size FROM public.previews WHERE job_id=$1 ORDER BY kind", job)
        assert [(p["kind"], p["status"], p["width"], p["height"]) for p in previews] == [
            ("poster", "UPLOADED", 720, 1280), ("video", "UPLOADED", 720, 1280)]
        assert all(len(p.content) <= 2_621_440 for p in puts) and len(puts) == 2
        # Only the proxy left the machine; the manifest still describes the master.
        assert [a["clip_id"] for a in row(db, job)["result"]["artifacts"]] == ["dQw4w9WgXcQ_c1"]
    finally:
        server.should_exit = True
