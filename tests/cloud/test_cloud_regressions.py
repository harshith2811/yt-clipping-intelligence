"""Regression tests for every defect found in the 2026-11-24 audits (cloud side)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import asyncpg
import pytest

from cloud_api.app.ratelimit import TokenBucketLimiter
from cloud_api.app.routers import join
from cloud_api.app.services.previews import prune_expired
from cloud_api.app.storage import StorageError
from ytc_cloud_testkit import (
    claim_one,
    do_sync,
    enqueue_job,
    make_world,
    pair_worker,
    user_claims,
    user_jwt,
)

REPO = Path(__file__).resolve().parents[2]
CLIP = "dQw4w9WgXcQ_c1"
SHA = "a" * 64


def auth(user):
    return {"Authorization": f"Bearer {user_jwt(user)}"}


def job_body(world, **kw):
    return {"workspace_id": str(world.workspace_id), "payload": {"steps": [{"id": "a", "capability": "media.probe"}]}, **kw}


def rendered(db, world, clip=CLIP, sha=SHA):
    """A finished job whose result lists the artifact, as the edge would have reported it."""
    job = enqueue_job(db, world)
    db.execute("UPDATE public.jobs SET state='SUCCEEDED', result=$2 WHERE id=$1", job,
               {"artifacts": [{"clip_id": clip, "sha256": sha}]})
    return job


def intent(client, world, user=None, clip=CLIP, **kw):
    return client.post(f"/api/v1/clips/{clip}/intents", headers=auth(user or world.editor_id), json={
        "workspace_id": str(world.workspace_id), "platform": "youtube", "destination_ref": "default",
        "metadata": {"title": "T"}, **kw})


def approve(client, user, data, sha=SHA, clip=CLIP, **kw):
    return client.post(f"/api/v1/clips/{clip}/approve", headers=auth(user), json={
        "intent_id": data["intent_id"], "artifact_sha256": sha, "metadata_hash": data["metadata_hash"], **kw})


# ------------------------------------------------------------------ credentials

@pytest.mark.parametrize("inputs", [{"access_token": "x"}, {"nested": [{"Refresh-Token": "x"}]}, {"x": "ya29.abcdefghijklmnop"},
                                    {"headers": {"Authorization": "x"}}])
def test_api_refuses_credentials_without_echoing_them(client, world, inputs):
    body = job_body(world)
    body["payload"]["steps"][0]["inputs"] = inputs
    resp = client.post("/api/v1/jobs", json=body, headers=auth(world.editor_id))
    assert resp.status_code == 422 and "ya29" not in resp.text


@pytest.mark.parametrize("payload", [{"steps": [{"inputs": {"access_token": "x"}}]}, {"a": {"b": {"client_secret": "x"}}},
                                     {"x": "1//0abcdefghijklmnopqrstuv"}])
def test_database_refuses_credentials_on_direct_insert(db, world, payload):
    with pytest.raises(asyncpg.PostgresError) as err:
        enqueue_job(db, world, payload=payload)
    assert err.value.sqlstate == "YC422"


def test_ordinary_words_are_not_credentials(db, world):
    enqueue_job(db, world, payload={"title": 'How I said "access_token": to my secret', "tokens_used": 3})


# ------------------------------------------------------------------ jobs

@pytest.mark.parametrize("job_type", ["RENDER", "PUBLISH", "CUSTOM"])
def test_every_job_type_must_be_a_jobspec(client, world, job_type):
    resp = client.post("/api/v1/jobs", json=job_body(world, job_type=job_type, payload={"nonsense": 1}), headers=auth(world.editor_id))
    assert resp.status_code == 422


def test_step_capabilities_are_required_on_every_insert_path(client, db, world):
    payload = {"steps": [{"id": "a", "capability": "render.h264.nvenc"}, {"id": "b", "capability": "asr.whisper.cuda"}]}
    api = client.post("/api/v1/jobs", json=job_body(world, payload=payload, required_capabilities=["x.y"]), headers=auth(world.editor_id))
    direct = enqueue_job(db, world, payload=payload)
    get = lambda j: db.fetchval("SELECT required_capabilities FROM public.jobs WHERE id=$1", j)  # noqa: E731
    assert get(uuid.UUID(api.json()["job_id"])) == ["asr.whisper.cuda", "render.h264.nvenc", "x.y"]
    assert get(direct) == ["asr.whisper.cuda", "render.h264.nvenc"]


def test_workspace_is_never_guessed(client, db, world):
    other = make_world(db)
    db.execute("INSERT INTO public.memberships VALUES ($1,$2,'admin')", other.workspace_id, world.owner_id)
    body = job_body(world)
    del body["workspace_id"]
    assert client.post("/api/v1/jobs", json=body, headers=auth(world.editor_id)).status_code == 201
    assert client.post("/api/v1/jobs", json=body, headers=auth(world.owner_id)).status_code == 400
    assert client.post("/api/v1/devices/pair/start", json={}, headers=auth(world.owner_id)).status_code == 400
    assert client.post("/api/v1/devices/pair/start", json={}, headers=auth(world.admin_id)).status_code == 201
    names = {w["id"]: w["role"] for w in client.get("/api/v1/workspaces", headers=auth(world.owner_id)).json()}
    assert names == {str(world.workspace_id): "owner", str(other.workspace_id): "admin"}


def test_every_priority_in_the_contract_is_storable(client, world):
    for priority in (1, 10):
        assert client.post("/api/v1/jobs", json=job_body(world, priority=priority), headers=auth(world.editor_id)).status_code == 201


def test_cancel_reports_the_truth(client, db, world):
    job = enqueue_job(db, world)
    resp = client.post(f"/api/v1/jobs/{job}/cancel", headers=auth(world.editor_id))
    assert resp.json()["status"] == "canceled"
    assert db.fetchval("SELECT finished_at IS NOT NULL FROM public.jobs WHERE id=$1", job)
    assert client.post(f"/api/v1/jobs/{job}/cancel", headers=auth(world.editor_id)).status_code == 409
    assert client.post(f"/api/v1/jobs/{job}/cancel", headers=auth(world.outsider_id)).status_code == 404


def test_viewers_cannot_cancel(client, db, world):
    job = enqueue_job(db, world)
    assert client.post(f"/api/v1/jobs/{job}/cancel", headers=auth(world.viewer_id)).status_code == 403
    row = db.fetchrow("SELECT state, cancel_requested FROM public.jobs WHERE id=$1", job)
    assert (row["state"], row["cancel_requested"]) == ("QUEUED", False)


def test_new_attempt_is_not_masked_by_the_previous_ones_sequence(client, db, world):
    worker = pair_worker(client, world)
    job = enqueue_job(db, world)
    claim_one(client, worker)
    do_sync(client, worker, worker.sync_body(events=[worker.complete(job, 1, 10000, "JOB_FAILED", error_code="X_FAILED", retryable=True)]))
    db.execute("UPDATE public.jobs SET available_at = now() WHERE id=$1", job)
    claim_one(client, worker)
    do_sync(client, worker, worker.sync_body(events=[worker.progress(job, 2, 1, 40, "RENDERING")]))
    row = db.fetchrow("SELECT state, progress_percent FROM public.jobs WHERE id=$1", job)
    assert (row["state"], row["progress_percent"]) == ("RUNNING", 40)


# ------------------------------------------------------------------ approval

def test_approval_needs_the_rendered_artifact_and_stored_metadata(client, db, world):
    rendered(db, world)
    data = intent(client, world).json()
    assert approve(client, world.editor_id, data, sha="b" * 64).status_code == 422
    assert approve(client, world.editor_id, data, metadata_hash="c" * 64).status_code == 422
    assert approve(client, world.viewer_id, data).status_code == 403
    assert approve(client, world.outsider_id, data).status_code == 404
    assert approve(client, world.editor_id, data).status_code == 200
    assert approve(client, world.editor_id, data).status_code == 409
    events = [r["event_type"] for r in db.fetch("SELECT event_type FROM public.audit_events WHERE workspace_id=$1 ORDER BY seq", world.workspace_id)]
    assert events == ["PUBLISH_INTENT_CREATED", "CLIP_APPROVED"]


def test_unrendered_clip_cannot_get_an_intent(client, world):
    assert intent(client, world).status_code == 404


def test_each_platform_is_approved_separately(client, db, world):
    rendered(db, world)
    youtube = intent(client, world).json()
    instagram = intent(client, world, platform="instagram", destination_ref="17841").json()
    assert intent(client, world).status_code == 409
    approve(client, world.editor_id, instagram)
    states = {r["platform"]: r["state"] for r in db.fetch("SELECT platform, state FROM public.publish_intents WHERE workspace_id=$1", world.workspace_id)}
    assert states == {"youtube": "REVIEW_REQUIRED", "instagram": "APPROVED"} and youtube["metadata_hash"] != instagram["metadata_hash"]


def test_member_of_several_workspaces_can_approve_in_each(client, db):
    a, b = make_world(db), make_world(db)
    db.execute("INSERT INTO public.memberships VALUES ($1,$2,'editor')", b.workspace_id, a.owner_id)
    for w in (a, b):
        rendered(db, w)
        assert approve(client, a.owner_id, intent(client, w, a.owner_id).json()).status_code == 200


def test_tenants_with_the_same_clip_id_are_isolated(client, db):
    a, b = make_world(db), make_world(db)
    for w in (a, b):
        rendered(db, w)
    mine, theirs = intent(client, a).json(), intent(client, b).json()
    assert approve(client, a.owner_id, theirs).status_code == 404
    assert approve(client, a.owner_id, mine).status_code == 200 and approve(client, b.owner_id, theirs).status_code == 200


def test_intent_metadata_is_limited_to_visible_fields(client, db, world):
    rendered(db, world)
    assert intent(client, world, metadata={"title": "x", "access_token": "y"}).status_code == 422
    assert intent(client, world, metadata={"video_path": "x"}).status_code == 422


@pytest.mark.parametrize("start,target", [("CANCELED", "APPROVED"), ("FAILED", "PUBLISHING"), ("PUBLISHED", "APPROVED"),
                                          ("RECONCILE_REQUIRED", "PUBLISHING"), ("REVIEW_REQUIRED", "PUBLISHED")])
def test_illegal_transitions_are_impossible_in_the_database(db, world, start, target):
    iid = db.fetchval(
        "INSERT INTO public.publish_intents (workspace_id, clip_id, platform, destination_ref, idempotency_key, state, approved_by, "
        "approved_at, artifact_sha256, metadata_hash) VALUES ($1,$2,'youtube','d',$3,$4,$5,now(),$6,$6) RETURNING id",
        world.workspace_id, CLIP, uuid.uuid4().hex, start, world.owner_id, SHA)
    with pytest.raises(asyncpg.PostgresError) as err:
        db.execute("UPDATE public.publish_intents SET state=$2 WHERE id=$1", iid, target)
    assert err.value.sqlstate == "YC409"


def test_a_human_can_resolve_an_unknown_outcome(client, db, world):
    rendered(db, world)
    data = intent(client, world).json()
    approve(client, world.editor_id, data)
    iid = uuid.UUID(data["intent_id"])
    for state in ("PUBLISHING", "RECONCILE_REQUIRED"):
        db.execute("UPDATE public.publish_intents SET state=$2 WHERE id=$1", iid, state)
    body = {"intent_id": data["intent_id"], "outcome": "FAILED"}
    assert client.post(f"/api/v1/clips/{CLIP}/resolve", json=body, headers=auth(world.viewer_id)).status_code == 403
    assert client.post(f"/api/v1/clips/{CLIP}/resolve", json=body, headers=auth(world.editor_id)).status_code == 200
    assert client.post(f"/api/v1/clips/{CLIP}/resolve", json=body, headers=auth(world.editor_id)).status_code == 409
    assert intent(client, world).status_code == 201  # a fresh intent may now be created


@pytest.mark.parametrize("owner", ["this-job", "another-job", "another-workspace"])
def test_a_worker_settles_only_the_intents_of_its_own_job(client, db, world, owner):
    """A compromised worker must not mark someone else's post as published."""
    worker = pair_worker(client, world)
    job = enqueue_job(db, world)
    claim_one(client, worker)
    active_job = enqueue_job(db, world) if owner == "another-job" else job
    workspace = make_world(db).workspace_id if owner == "another-workspace" else world.workspace_id
    iid = db.fetchval(
        "INSERT INTO public.publish_intents (workspace_id, clip_id, platform, destination_ref, idempotency_key, state, approved_by, "
        "approved_at, artifact_sha256, metadata_hash, active_job_id) VALUES ($1,$2,'youtube','d',$3,'PUBLISHING',$4,now(),$5,$5,$6) "
        "RETURNING id", workspace, CLIP, uuid.uuid4().hex, world.owner_id, SHA, active_job)
    do_sync(client, worker, worker.sync_body(events=[worker.complete(job, 1, 5, publish_results=[
        {"intent_id": str(iid), "state": "PUBLISHED", "provider_video_id": "forged"}])]))
    assert db.fetchval("SELECT state FROM public.jobs WHERE id=$1", job) == "SUCCEEDED"
    row = db.fetchrow("SELECT state, provider_video_id FROM public.publish_intents WHERE id=$1", iid)
    if owner == "this-job":  # proves the same report is accepted when it is legitimate
        assert (row["state"], row["provider_video_id"]) == ("PUBLISHED", "forged")
    else:
        assert row["state"] != "PUBLISHED" and row["provider_video_id"] is None


# ------------------------------------------------------------------ previews

def grant(client, worker, job, sha=SHA, size=1000):
    resp = client.post("/api/v1/worker/preview-grant", headers=worker.headers(), json={
        "job_id": str(job), "fence": 1, "clip_id": CLIP, "kind": "video", "content_type": "video/mp4", "byte_size": size,
        "width": 720, "height": 1280, "duration_s": 5, "sha256": sha})
    assert resp.status_code == 201, resp.text
    return resp.json()


def complete(client, worker, job, sha=SHA, size=1000, **kw):
    return client.post("/api/v1/worker/preview-complete", headers={"X-Worker-Token": worker.token}, json={
        "job_id": str(job), "fence": 1, "clip_id": CLIP, "kind": "video", "sha256": sha, "byte_size": size, **kw})


@pytest.fixture
def leased(client, db, world):
    worker = pair_worker(client, world)
    job = enqueue_job(db, world)
    claim_one(client, worker)
    return worker, job


def test_preview_must_exist_in_storage(client, db, leased, storage_recorder):
    worker, job = leased
    g = grant(client, worker, job)
    assert complete(client, worker, job).status_code == 409
    storage_recorder.objects[g["object_path"]] = 999
    assert complete(client, worker, job).status_code == 400
    storage_recorder.objects[g["object_path"]] = 1000
    assert complete(client, worker, job).status_code == 200
    assert complete(client, worker, job).status_code == 200  # idempotent
    assert db.fetchval("SELECT status FROM public.previews WHERE job_id=$1", job) == "UPLOADED"


def test_rerendered_preview_completes_its_own_grant(client, db, leased, storage_recorder):
    worker, job = leased
    first, second = grant(client, worker, job, "a" * 64), grant(client, worker, job, "b" * 64)
    storage_recorder.objects[second["object_path"]] = 1000
    assert complete(client, worker, job, "b" * 64).status_code == 200
    assert complete(client, worker, job, "c" * 64).status_code == 404
    assert complete(client, worker, job, "b" * 64, preview_id=first["preview_id"]).status_code == 400
    states = {str(r["id"]): r["status"] for r in db.fetch("SELECT id, status FROM public.previews WHERE job_id=$1", job)}
    assert states == {first["preview_id"]: "GRANTED", second["preview_id"]: "UPLOADED"}


def test_expired_previews_are_deleted_from_storage_before_the_row(client, db, leased, storage_recorder):
    worker, job = leased
    g = grant(client, worker, job)
    storage_recorder.objects[g["object_path"]] = 1000
    db.execute("UPDATE public.previews SET created_at = now() - interval '25 hours', retention_expires_at = now() - interval '1 hour' WHERE job_id=$1", job)
    db.fetch("SELECT * FROM public.ytc_housekeeping()")
    state = lambda: db.fetchval("SELECT status FROM public.previews WHERE job_id=$1", job)  # noqa: E731
    storage = client.app.state.storage

    async def prune():
        pool = await asyncpg.create_pool(db.dsn, min_size=1, max_size=1)
        try:
            return await prune_expired(pool, storage, "previews")
        finally:
            await pool.close()
    storage_recorder.fail = True
    with pytest.raises(StorageError):
        asyncio.run(prune())
    assert state() == "EXPIRED"  # still scheduled for deletion
    storage_recorder.fail = False
    while asyncio.run(prune()):
        pass
    assert state() == "DELETED" and g["object_path"] in storage_recorder.deleted


def test_no_operational_function_is_callable_by_clients(db):
    for role in ("anon", "authenticated"):
        exposed = {r["proname"] for r in db.fetch(
            "SELECT proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname IN ('public','private') "
            "AND has_function_privilege($1, p.oid, 'execute') AND has_schema_privilege($1, n.oid, 'usage')", role)}
        assert exposed <= {"ytc_has_role", "ytc_device_active"}
    defs = " ".join(r["d"] for r in db.fetch("SELECT pg_get_functiondef(p.oid) d FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                                             "WHERE n.nspname IN ('public','private') AND p.prokind='f'"))
    assert "ytc_reap_housekeeping" not in defs


# ------------------------------------------------------------------ rate limits

def test_valid_devices_behind_one_address_are_never_throttled_together(app_factory, db):
    client = app_factory()
    client.app.state.limiters.pairing_ip = TokenBucketLimiter(100, 1)
    client.app.state.limiters.unauthenticated_ip = TokenBucketLimiter(100, 1)
    devices = [pair_worker(client, make_world(db), f"N{i}") for i in range(9)]
    codes = [do_sync(client, d, d.sync_body()).status_code for _ in range(5) for d in devices]
    assert codes == [200] * 45


def test_failed_device_logins_are_throttled(client):
    codes = [client.post("/api/v1/worker/sync", json={}, headers={"X-Worker-Token": f"ytw1.{uuid.uuid4().hex}.{'A' * 43}"}).status_code
             for _ in range(60)]
    assert codes[0] == 401 and codes.count(401) <= 35 and codes[-1] == 429


def test_join_is_rate_limited(client):
    codes = [client.get("/join/PAIR-ABCDEF").status_code for _ in range(15)]
    assert codes[-1] == 429


# ------------------------------------------------------------------ devices, config, CI

def test_devices_show_real_hardware_and_never_invent_values(client, db, world):
    pair_worker(client, world)
    d = client.get("/api/v1/devices", headers=auth(world.viewer_id)).json()[0]
    assert (d["cpu"], d["threads"], d["ramGb"], d["vramMb"], d["encoder"]) == ("Intel Core i5-10300H", 8, 16.0, 4096, "h264_nvenc")
    db.execute("UPDATE public.devices SET hardware_profile='{}' WHERE workspace_id=$1", world.workspace_id)
    d = client.get("/api/v1/devices", headers=auth(world.viewer_id)).json()[0]
    assert [d[k] for k in ("cpu", "threads", "ramGb", "vramMb", "encoder", "freeDiskGb")] == [None] * 6


def test_realtime_grant_is_complete_or_absent(client, app_factory, db, world):
    worker = pair_worker(client, world)
    g = do_sync(client, worker, worker.sync_body()).json()["realtime"]
    assert g["apikey"] == "test-public-anon-key" and g["filter"] == f"workspace_id=eq.{world.workspace_id}"
    other = app_factory(supabase_anon_key=None)
    w2 = pair_worker(other, make_world(db))
    assert do_sync(other, w2, w2.sync_body()).json()["realtime"] is None


def test_documented_configuration_matches_the_code():
    env = (REPO / ".env.example").read_text(encoding="utf-8")
    docs = (REPO / "docs/DEPLOY_RENDER_SUPABASE.md").read_text(encoding="utf-8")
    for name in ("DATABASE_URL", "PAIRING_CODE_PEPPER", "PUBLIC_API_BASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY",
                 "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_JWT_SECRET", "CORS_ALLOWED_ORIGINS", "TRUSTED_PROXY_HOPS"):
        assert name in env and name in docs, name
    assert "SUPABASE_SERVICE_KEY" not in env + docs


def test_ci_installs_every_first_party_package():
    ci = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    for name in ("ytc_protocol", "ytc_edge", "ytc_backends"):
        assert f"packages/{name}" in ci
    assert '"3.10"' not in ci


# ------------------------------------------------------------------ installer

@pytest.fixture
def dist(tmp_path):
    for name in join.WHEELS:
        (tmp_path / f"{name}-1.0.0-py3-none-any.whl").write_bytes(name.encode())
    shutil.copy2(REPO / "packages/locks" / join.LOCK_FILE, tmp_path / join.LOCK_FILE)
    return tmp_path


def test_installer_payload_is_hash_pinned_and_served(app_factory, dist):
    client = app_factory(dist_dir=str(dist))
    script = client.get("/join/PAIR-ABCDEF").text
    assert "@@" not in script and "--trusted-host" not in script and "--require-hashes" in script
    assert "--no-index" in script and "LASTEXITCODE" in script and "ytc-edge pair" in script
    assert join.PYTHON_SHA256 in script and join.FFMPEG_SHA256 in script
    files = re.findall(r"/dist/([^\"]+)\" '[^']+' '([0-9a-f]{64})'", script)
    assert len(files) == 4
    for name, sha in files:
        assert hashlib.sha256(client.get(f"/dist/{name}").content).hexdigest() == sha
    assert client.get("/dist/..%2f..%2fetc%2fpasswd").status_code == 404
    assert client.get("/dist/other.whl").status_code in (404, 429)


def test_installer_is_unavailable_without_its_payload(app_factory, tmp_path):
    resp = app_factory(dist_dir=str(tmp_path / "none")).get("/join/PAIR-ABCDEF")
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "INSTALLER_UNAVAILABLE"


def test_invalid_code_is_refused_and_never_embedded(app_factory, dist):
    client = app_factory(dist_dir=str(dist))
    assert client.get("/join/INVALID").status_code == 400
    with pytest.raises(ValueError):
        join.generate_install_script("https://x'; calc; '", "PAIR-ABCDEF", join.dist_manifest(str(dist)))


def test_dependency_lock_is_fully_pinned():
    lines = (REPO / "packages/locks" / join.LOCK_FILE).read_text().splitlines()
    assert len(lines) > 20 and all(re.match(r"^[A-Za-z0-9._-]+==[^ ]+ --hash=sha256:[0-9a-f]{64}$", line) for line in lines)


@pytest.mark.skipif(shutil.which("powershell") is None, reason="needs Windows PowerShell")
def test_installer_functions_fail_closed(dist, tmp_path):
    """Runs the script's own helper functions: a bad hash or a failing tool must stop the install."""
    script = join.generate_install_script("http://127.0.0.1:1", "PAIR-ABCDEF", join.dist_manifest(str(dist)))
    helpers = script[: script.index("Write-Host '>>> [1/6]")]
    served = tmp_path / "file.bin"
    served.write_text("tampered")
    runner = tmp_path / "t.ps1"
    runner.write_text(helpers + f"""
function Invoke-WebRequest {{ param([switch]$UseBasicParsing, $Uri, $OutFile) Copy-Item '{served}' $OutFile }}
try {{ Get-Verified 'http://x' 'f.bin' ('0' * 64) | Out-Null; 'HASH:CONTINUED' }} catch {{ 'HASH:STOPPED' }}
try {{ Invoke-Checked 'tool' 'cmd' @('/c', 'exit 3'); 'EXIT:CONTINUED' }} catch {{ 'EXIT:STOPPED' }}
try {{ Invoke-Checked 'tool' 'cmd' @('/c', 'echo warn 1>&2'); 'STDERR:CONTINUED' }} catch {{ 'STDERR:STOPPED' }}
""", encoding="utf-8")
    import os
    out = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)], capture_output=True, text=True,
                         env={**os.environ, "LOCALAPPDATA": str(tmp_path)}).stdout
    assert "HASH:STOPPED" in out and "EXIT:STOPPED" in out and "STDERR:CONTINUED" in out
    parse = subprocess.run(["powershell", "-NoProfile", "-Command", "$e=$null;[void][Management.Automation.Language.Parser]::ParseInput("
                            "[Console]::In.ReadToEnd(),[ref]$null,[ref]$e);$e.Count"], input=script, capture_output=True, text=True).stdout
    assert parse.strip() == "0"


def test_rls_still_blocks_client_writes_to_intents(db, world):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(user_claims(world.owner_id), "UPDATE public.publish_intents SET state='APPROVED'", method="execute")
