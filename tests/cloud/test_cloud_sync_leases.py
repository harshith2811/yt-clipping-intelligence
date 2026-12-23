"""Integration tests: atomic claims, monotonic fencing, events, renewal and replay shield."""

from __future__ import annotations

import threading
import uuid

from ytc_cloud_testkit import (
    claim_one,
    do_sync,
    enqueue_job,
    make_world,
    pair_worker,
)

ARTIFACT = {"clip_id": "dQw4w9WgXcQ_c1", "sha256": "d" * 64, "duration_s": 41.5, "width": 1080,
            "height": 1920, "byte_size": 12_345_678}


def job_row(db, job_id):
    return db.fetchrow("SELECT * FROM public.jobs WHERE id = $1", job_id)


def expire_lease(db, job_id):
    db.execute("UPDATE public.jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", job_id)


def test_claim_progress_and_success_lifecycle(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world, payload={"video_id": "dQw4w9WgXcQ", "clips": [[10, 55]]})

    claimed = claim_one(client, worker)
    assert claimed["job_id"] == str(job_id) and claimed["fence"] == 1 and claimed["attempt"] == 1
    assert claimed["payload"] == {"video_id": "dQw4w9WgXcQ", "clips": [[10, 55]]}
    row = job_row(db, job_id)
    assert row["state"] == "LEASED" and row["lease_device_id"] == worker.device_id and row["fence_seq"] == 1

    progress = worker.progress(job_id, 1, seq=1, pct=65)
    resp = do_sync(client, worker, worker.sync_body(events=[progress], leases=[{"job_id": str(job_id), "fence": 1}]))
    body = resp.json()
    assert body["acked_event_ids"] == [progress["event_id"]] and body["rejections"] == []
    assert body["leases"][0]["fence"] == 1 and body["next_sync_seconds"] == 30
    row = job_row(db, job_id)
    assert (row["state"], row["stage"], row["progress_percent"]) == ("RUNNING", "TRANSCRIBING", 65)

    done = worker.complete(job_id, 1, seq=2, artifacts=[ARTIFACT])
    body = do_sync(client, worker, worker.sync_body(events=[done], leases=[{"job_id": str(job_id), "fence": 1}])).json()
    assert body["acked_event_ids"] == [done["event_id"]]
    assert body["leases"] == [] and body["commands"] == []  # finished job's lease silently dropped
    row = job_row(db, job_id)
    assert row["state"] == "SUCCEEDED" and row["progress_percent"] == 100
    assert row["lease_device_id"] is None and row["lease_expires_at"] is None
    assert row["result"]["artifacts"][0]["clip_id"] == "dQw4w9WgXcQ_c1"
    lease = db.fetchrow("SELECT release_reason, released_at FROM public.job_leases WHERE job_id = $1", job_id)
    assert lease["release_reason"] == "SUCCEEDED" and lease["released_at"] is not None


def test_stale_worker_is_fenced_out_after_lease_expiry(client, db, world):
    """Invariant 2: split-brain worker A cannot overwrite worker B after re-lease."""
    worker_a = pair_worker(client, world, "NODE-A")
    worker_b = pair_worker(client, world, "NODE-B")
    job_id = enqueue_job(db, world)

    assert claim_one(client, worker_a)["fence"] == 1
    expire_lease(db, job_id)  # A freezes (network drop) past its 120 s lease

    claimed_b = claim_one(client, worker_b)
    assert claimed_b["job_id"] == str(job_id) and claimed_b["fence"] == 2 and claimed_b["attempt"] == 2

    # A wakes up and tries to report completion and renew its lease.
    late = worker_a.complete(job_id, 1, seq=9, artifacts=[ARTIFACT])
    body = do_sync(client, worker_a, worker_a.sync_body(
        events=[late], leases=[{"job_id": str(job_id), "fence": 1}])).json()
    assert body["acked_event_ids"] == []
    assert body["rejections"][0]["code"] == "STALE_LEASE" and body["rejected_event_ids"] == [late["event_id"]]
    assert body["commands"] == [{"type": "ABANDON_JOB", "job_id": str(job_id),
                                 "reason": "STALE_LEASE: current fence is 2"}]
    row = job_row(db, job_id)
    assert row["state"] == "LEASED" and row["lease_device_id"] == worker_b.device_id and row["fence_seq"] == 2
    assert row["result"] is None

    # B finishes normally under fence 2.
    ok = worker_b.complete(job_id, 2, seq=1, artifacts=[ARTIFACT])
    assert do_sync(client, worker_b, worker_b.sync_body(events=[ok])).json()["acked_event_ids"] == [ok["event_id"]]
    assert job_row(db, job_id)["state"] == "SUCCEEDED"
    reasons = [r["release_reason"] for r in db.fetch(
        "SELECT release_reason FROM public.job_leases WHERE job_id = $1 ORDER BY fence_seq", job_id)]
    assert reasons == ["EXPIRED", "SUCCEEDED"]


def test_lapsed_but_unclaimed_lease_can_still_be_renewed(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world)
    claim_one(client, worker)
    expire_lease(db, job_id)
    body = do_sync(client, worker, worker.sync_body(
        events=[worker.progress(job_id, 1, seq=1)], leases=[{"job_id": str(job_id), "fence": 1}])).json()
    assert body["rejections"] == [] and body["leases"][0]["job_id"] == str(job_id)
    assert job_row(db, job_id)["state"] == "RUNNING"


def test_duplicate_events_are_idempotent_and_out_of_order_progress_ignored(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world)
    claim_one(client, worker)
    newer = worker.progress(job_id, 1, seq=5, pct=80, stage="RENDERING")
    older = worker.progress(job_id, 1, seq=3, pct=20, stage="DOWNLOADING")
    body = do_sync(client, worker, worker.sync_body(events=[newer, older])).json()
    assert sorted(body["acked_event_ids"]) == sorted([newer["event_id"], older["event_id"]])
    row = job_row(db, job_id)
    assert (row["stage"], row["progress_percent"], row["last_event_seq"]) == ("RENDERING", 80, 5)

    # Outbox redelivery after a dropped response: acked again, applied once.
    again = do_sync(client, worker, worker.sync_body(events=[newer])).json()
    assert again["acked_event_ids"] == [newer["event_id"]]
    assert db.fetchval("SELECT count(*) FROM public.job_events WHERE job_id = $1", job_id) == 2


def test_retryable_failure_backs_off_then_exhausts_attempts(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world, max_attempts=2)

    claim_one(client, worker)
    fail = worker.complete(job_id, 1, seq=1, type_="JOB_FAILED", error_code="NVENC_INIT_FAILED",
                           error_message="encoder busy", retryable=True)
    do_sync(client, worker, worker.sync_body(events=[fail]))
    row = job_row(db, job_id)
    assert row["state"] == "RETRY_WAIT" and row["error"]["code"] == "NVENC_INIT_FAILED"
    # Not claimable until the backoff window elapses.
    assert do_sync(client, worker, worker.sync_body(claim={"max_jobs": 1})).json()["claimed_jobs"] == []
    db.execute("UPDATE public.jobs SET available_at = now() WHERE id = $1", job_id)

    second = claim_one(client, worker)
    assert second["fence"] == 2 and second["attempt"] == 2
    fail2 = worker.complete(job_id, 2, seq=1, type_="JOB_FAILED", error_code="NVENC_INIT_FAILED", retryable=True)
    do_sync(client, worker, worker.sync_body(events=[fail2]))
    row = job_row(db, job_id)
    assert row["state"] == "FAILED" and row["finished_at"] is not None


def test_expired_lease_with_exhausted_attempts_fails(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world, max_attempts=1)
    claim_one(client, worker)
    expire_lease(db, job_id)
    reaped = db.fetch("SELECT * FROM public.ytc_reap_expired_leases($1)", world.workspace_id)
    assert [(r["job_id"], r["new_state"]) for r in reaped] == [(job_id, "FAILED")]
    assert job_row(db, job_id)["error"]["code"] == "LEASE_EXPIRED"


def test_blocked_resource_does_not_consume_an_attempt(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world, max_attempts=1)
    claim_one(client, worker)
    blocked = worker.complete(job_id, 1, seq=1, type_="JOB_BLOCKED", blocked_reason="RESOURCE",
                              error_code="DISK_FULL", error_message="2 GB free")
    do_sync(client, worker, worker.sync_body(events=[blocked]))
    row = job_row(db, job_id)
    assert row["state"] == "BLOCKED_RESOURCE" and row["attempts"] == 0
    db.execute("UPDATE public.jobs SET available_at = now() WHERE id = $1", job_id)
    assert claim_one(client, worker)["fence"] == 2


def test_policy_block_is_never_auto_retried(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world)
    claim_one(client, worker)
    ev = worker.complete(job_id, 1, seq=1, type_="JOB_BLOCKED", blocked_reason="POLICY", error_code="RIGHTS_UNVERIFIED")
    do_sync(client, worker, worker.sync_body(events=[ev]))
    db.execute("UPDATE public.jobs SET available_at = now() - interval '1 hour' WHERE id = $1", job_id)
    assert do_sync(client, worker, worker.sync_body(claim={"max_jobs": 1})).json()["claimed_jobs"] == []
    assert job_row(db, job_id)["state"] == "BLOCKED_POLICY"


def test_cancel_flow_for_queued_and_leased_jobs(client, db, world):
    from ytc_cloud_testkit import user_claims

    worker = pair_worker(client, world)
    queued = enqueue_job(db, world)
    leased = enqueue_job(db, world, priority=9)
    assert claim_one(client, worker)["job_id"] == str(leased)  # higher priority first

    for job_id in (queued, leased):
        db.as_role(user_claims(world.editor_id), "UPDATE public.jobs SET cancel_requested = true WHERE id = $1",
                   job_id, method="execute")
    assert job_row(db, queued)["state"] == "CANCELED"  # never leased: cancels immediately
    assert job_row(db, leased)["state"] == "LEASED"

    body = do_sync(client, worker, worker.sync_body(leases=[{"job_id": str(leased), "fence": 1}])).json()
    assert body["commands"] == [{"type": "CANCEL_JOB", "job_id": str(leased), "reason": "cancel requested by user"}]
    ack = worker.complete(leased, 1, seq=1, type_="JOB_CANCELED")
    do_sync(client, worker, worker.sync_body(events=[ack]))
    assert job_row(db, leased)["state"] == "CANCELED"


def test_pinned_jobs_and_workspace_isolation(client, db, world):
    worker_a = pair_worker(client, world, "NODE-A")
    worker_b = pair_worker(client, world, "NODE-B")
    pinned_to_b = enqueue_job(db, world, device_id=worker_b.device_id)
    assert do_sync(client, worker_a, worker_a.sync_body(claim={"max_jobs": 1})).json()["claimed_jobs"] == []
    assert claim_one(client, worker_b)["job_id"] == str(pinned_to_b)

    other = make_world(db)
    intruder = pair_worker(client, other, "INTRUDER")
    foreign_job = enqueue_job(db, world)
    assert do_sync(client, intruder, intruder.sync_body(claim={"max_jobs": 2}, slots=2)).json()["claimed_jobs"] == []
    forged = intruder.complete(foreign_job, 1, seq=1, artifacts=[ARTIFACT])
    body = do_sync(client, intruder, intruder.sync_body(events=[forged])).json()
    assert body["rejections"][0]["code"] == "UNKNOWN_JOB"
    assert job_row(db, foreign_job)["state"] == "QUEUED"


def test_job_type_filter_and_slot_capacity(client, db, world):
    worker = pair_worker(client, world)
    enqueue_job(db, world, job_type="PUBLISH")
    analyze = enqueue_job(db, world, job_type="ANALYZE")
    enqueue_job(db, world, job_type="RENDER")
    body = do_sync(client, worker, worker.sync_body(
        claim={"max_jobs": 2, "job_types": ["ANALYZE"]}, slots=2)).json()
    assert [j["job_id"] for j in body["claimed_jobs"]] == [str(analyze)]
    assert do_sync(client, worker, worker.sync_body(claim={"max_jobs": 2}, slots=0)).json()["claimed_jobs"] == []
    assert len(do_sync(client, worker, worker.sync_body(claim={"max_jobs": 2}, slots=2)).json()["claimed_jobs"]) == 2


def test_concurrent_claims_never_double_lease(app_factory, db):
    world = make_world(db)
    client = app_factory()
    workers = [pair_worker(client, world, f"NODE-{i}") for i in range(4)]
    job_id = enqueue_job(db, world)
    results: list[list] = []
    barrier = threading.Barrier(len(workers))

    def run(w):
        barrier.wait()
        resp = do_sync(client, w, w.sync_body(claim={"max_jobs": 1}))
        results.append(resp.json()["claimed_jobs"])

    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r]
    assert len(results) == 4 and len(winners) == 1 and winners[0][0]["job_id"] == str(job_id)
    assert db.fetchval("SELECT count(*) FROM public.job_leases WHERE job_id = $1", job_id) == 1


def test_idempotency_replays_and_conflicts(client, db, world):
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world)
    enqueue_job(db, world)
    body = worker.sync_body(claim={"max_jobs": 1})
    key = "idem-claim-" + uuid.uuid4().hex

    first = do_sync(client, worker, body, idem=key)
    replay = do_sync(client, worker, body, idem=key)
    assert replay.headers.get("Idempotent-Replayed") == "true"
    strip = lambda b: {k: v for k, v in b.items() if k != "realtime"}  # noqa: E731
    assert strip(replay.json()) == strip(first.json())
    # The lost-response retry did NOT lease a second job.
    assert db.fetchval("SELECT count(*) FROM public.jobs WHERE workspace_id = $1 AND state = 'LEASED'",
                       world.workspace_id) == 1
    assert first.json()["claimed_jobs"][0]["job_id"] == str(job_id)

    conflict = do_sync(client, worker, worker.sync_body(), idem=key)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    missing = client.post("/api/v1/worker/sync", json=body, headers={"X-Worker-Token": worker.token})
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_envelope_validation(client, db, world):
    worker = pair_worker(client, world)
    other = pair_worker(client, world, "NODE-OTHER")
    wrong_device = worker.sync_body()
    wrong_device["device_id"] = str(other.device_id)
    assert do_sync(client, worker, wrong_device).status_code == 403

    bad_version = worker.sync_body()
    bad_version["protocol_version"] = 2
    resp = do_sync(client, worker, bad_version)
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "PROTOCOL_VERSION_UNSUPPORTED"

    leaky = worker.sync_body()
    leaky["heartbeat"]["refresh_token"] = "1//0g-secret"
    resp = do_sync(client, worker, leaky)
    assert resp.status_code == 422 and "1//0g-secret" not in resp.text


def test_heartbeat_updates_device_presence(client, db, world):
    worker = pair_worker(client, world)
    body = do_sync(client, worker, worker.sync_body(realtime_connected=True)).json()
    assert body["next_sync_seconds"] == 60 and body["realtime"]["access_token"]
    device = db.fetchrow("SELECT last_seen_at, capacity, realtime_connected FROM public.devices WHERE id = $1",
                         worker.device_id)
    assert device["last_seen_at"] is not None and device["realtime_connected"] is True
    assert device["capacity"]["free_disk_gb"] == 48.5
