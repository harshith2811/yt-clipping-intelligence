"""Integration tests: 720p micro-proxy upload grants (Invariants 9 & 10)."""

from __future__ import annotations

import uuid

from ytc_cloud_testkit import SERVICE_KEY, claim_one, enqueue_job, make_world, pair_worker


def grant_body(job_id, fence, *, clip_id="dQw4w9WgXcQ_c1", kind="video", **overrides):
    body = {"job_id": str(job_id), "fence": fence, "clip_id": clip_id, "kind": kind,
            "content_type": "video/mp4" if kind == "video" else "image/webp",
            "byte_size": 1_480_000 if kind == "video" else 28_000, "width": 720, "height": 1280,
            "duration_s": 45.0 if kind == "video" else None, "sha256": "f" * 64}
    body.update(overrides)
    return body


def request_grant(client, worker, body, idem=None):
    return client.post("/api/v1/worker/preview-grant", json=body, headers=worker.headers(idem))


def leased(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world)
    claim_one(client, worker)
    return worker, job_id


def test_grant_issues_signed_upload_url_without_persisting_it(client, db, world, storage_recorder):
    worker, job_id = leased(client, db, world)
    resp = request_grant(client, worker, grant_body(job_id, 1))
    assert resp.status_code == 201, resp.text
    grant = resp.json()
    assert grant["object_path"].startswith(f"{world.workspace_id}/{job_id}/dQw4w9WgXcQ_c1/")
    assert grant["object_path"].endswith(".mp4")
    assert grant["upload_url"].startswith("http://supabase.test/storage/v1/object/upload/sign/previews/")
    assert grant["upload_headers"] == {"Content-Type": "video/mp4", "x-upsert": "false"}

    call = storage_recorder.calls[-1]
    assert call.headers["authorization"] == f"Bearer {SERVICE_KEY}" and call.headers["x-upsert"] == "false"
    row = db.fetchrow("SELECT retention_expires_at - created_at AS ttl, status FROM public.previews WHERE id = $1",
                      uuid.UUID(grant["preview_id"]))
    assert row["ttl"].total_seconds() == 24 * 3600 and row["status"] == "GRANTED"
    stored = db.fetchval("SELECT response::text FROM private.api_idempotency WHERE response->>'preview_id' = $1",
                         grant["preview_id"])
    assert "token" not in stored and "upload_url" not in stored


def test_replay_reuses_reservation_and_re_signs(client, db, world, storage_recorder):
    worker, job_id = leased(client, db, world)
    body = grant_body(job_id, 1)
    first = request_grant(client, worker, body, idem="idem-preview-000001")
    second = request_grant(client, worker, body, idem="idem-preview-000001")
    assert first.json()["preview_id"] == second.json()["preview_id"]
    assert db.fetchval("SELECT count(*) FROM public.previews WHERE job_id = $1", job_id) == 1
    assert len(storage_recorder.calls) == 2


def test_stale_fence_is_rejected_with_409(client, db, world):
    worker, job_id = leased(client, db, world)
    resp = request_grant(client, worker, grant_body(job_id, 7))
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "STALE_LEASE"
    other = pair_worker(client, world, "NODE-OTHER")
    assert request_grant(client, other, grant_body(job_id, 1)).status_code == 409


def test_full_resolution_master_is_refused(client, db, world, storage_recorder):
    worker, job_id = leased(client, db, world)
    resp = request_grant(client, worker, grant_body(job_id, 1, width=1080, height=1920, byte_size=48_000_000))
    assert resp.status_code == 422
    assert storage_recorder.calls == []


def test_per_clip_and_daily_quotas(client, db):
    world = make_world(db, daily_preview_limit=4)
    worker, job_id = leased(client, db, world)
    for _ in range(3):
        assert request_grant(client, worker, grant_body(job_id, 1)).status_code == 201
    per_clip = request_grant(client, worker, grant_body(job_id, 1))
    assert per_clip.status_code == 429 and per_clip.json()["error"]["code"] == "QUOTA_EXCEEDED"
    assert request_grant(client, worker, grant_body(job_id, 1, kind="poster")).status_code == 201
    daily = request_grant(client, worker, grant_body(job_id, 1, clip_id="dQw4w9WgXcQ_c2"))
    assert daily.status_code == 429


def test_storage_failure_is_retryable_with_same_key(client, db, world, storage_recorder):
    worker, job_id = leased(client, db, world)
    storage_recorder.fail = True
    body = grant_body(job_id, 1)
    failed = request_grant(client, worker, body, idem="idem-preview-retry01")
    assert failed.status_code == 503 and failed.json()["error"]["code"] == "STORAGE_UNAVAILABLE"
    storage_recorder.fail = False
    ok = request_grant(client, worker, body, idem="idem-preview-retry01")
    assert ok.status_code == 201
    assert db.fetchval("SELECT count(*) FROM public.previews WHERE job_id = $1", job_id) == 1


def test_fails_closed_when_storage_not_configured(app_factory, db, world):
    client = app_factory(storage_enabled=False)
    worker, job_id = leased(client, db, world)
    resp = request_grant(client, worker, grant_body(job_id, 1))
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "STORAGE_NOT_CONFIGURED"
