"""Integration tests: Row-Level Security enclosure, DB-level guards, and the audit hash chain."""

from __future__ import annotations

import asyncpg
import pytest

from ytc_cloud_testkit import enqueue_job, make_world, pair_worker, user_claims


def device_claims(worker, workspace_id):
    return {"sub": str(worker.device_id), "role": "authenticated", "aud": "authenticated",
            "ytc_kind": "device", "device_id": str(worker.device_id), "workspace_id": str(workspace_id)}


def test_members_only_see_their_workspace(db, world):
    other = make_world(db)
    mine = enqueue_job(db, world)
    theirs = enqueue_job(db, other)
    seen = {r["id"] for r in db.as_role(user_claims(world.viewer_id), "SELECT id FROM public.jobs")}
    assert mine in seen and theirs not in seen
    assert db.as_role(user_claims(world.outsider_id), "SELECT id FROM public.jobs WHERE id = $1", mine) == []
    visible = [r["id"] for r in db.as_role(user_claims(world.viewer_id), "SELECT id FROM public.workspaces")]
    assert visible == [world.workspace_id]


def test_anon_sees_nothing_and_cannot_write(db, world):
    enqueue_job(db, world)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(None, "SELECT * FROM public.jobs", role="anon")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(None, "SELECT * FROM private.device_credentials", role="authenticated")


def test_viewer_cannot_enqueue_and_editor_cannot_forge_lease_columns(db, world):
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        enqueue_job(db, world, as_user=world.viewer_id)
    job_id = enqueue_job(db, world)
    for column, value in (("fence_seq", 99), ("state", "'SUCCEEDED'"), ("lease_device_id", "NULL")):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            db.as_role(user_claims(world.editor_id), f"UPDATE public.jobs SET {column} = {value} WHERE id = $1",
                       job_id, method="execute")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(user_claims(world.editor_id),
                   "INSERT INTO public.jobs (workspace_id, job_type, fence_seq) VALUES ($1, 'RENDER', 50)",
                   world.workspace_id, method="execute")


def test_insert_trigger_normalizes_server_owned_columns(db, world):
    job_id = db.fetchval(  # even the owner role cannot smuggle lease state in
        "INSERT INTO public.jobs (workspace_id, job_type, state, fence_seq, attempts) "
        "VALUES ($1, 'RENDER', 'SUCCEEDED', 42, 7) RETURNING id", world.workspace_id)
    row = db.fetchrow("SELECT state, fence_seq, attempts FROM public.jobs WHERE id = $1", job_id)
    assert dict(row) == {"state": "QUEUED", "fence_seq": 0, "attempts": 0}


def test_cross_workspace_insert_is_denied(db, world):
    other = make_world(db)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(user_claims(world.editor_id),
                   "INSERT INTO public.jobs (workspace_id, job_type) VALUES ($1, 'RENDER')",
                   other.workspace_id, method="execute")


def test_daily_job_quota_is_durable(db):
    world = make_world(db, daily_job_limit=3)
    for _ in range(3):
        enqueue_job(db, world)
    with pytest.raises(asyncpg.PostgresError) as exc:
        enqueue_job(db, world)
    assert exc.value.sqlstate == "YC429" and "QUOTA_EXCEEDED" in str(exc.value)


def test_fence_is_monotonic_and_cancel_is_one_way(db, world):
    job_id = enqueue_job(db, world)
    db.execute("UPDATE public.jobs SET fence_seq = 5 WHERE id = $1", job_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("UPDATE public.jobs SET fence_seq = 4 WHERE id = $1", job_id)
    db.execute("UPDATE public.jobs SET cancel_requested = true WHERE id = $1", job_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("UPDATE public.jobs SET cancel_requested = false WHERE id = $1", job_id)


def test_lease_consistency_constraint(db, world):
    job_id = enqueue_job(db, world)
    with pytest.raises(asyncpg.CheckViolationError):
        db.execute("UPDATE public.jobs SET state = 'LEASED' WHERE id = $1", job_id)


def test_device_realtime_token_sees_only_its_own_queue(client, db, world):
    worker_a = pair_worker(client, world, "NODE-A")
    worker_b = pair_worker(client, world, "NODE-B")
    unpinned = enqueue_job(db, world)
    pinned_a = enqueue_job(db, world, device_id=worker_a.device_id)
    pinned_b = enqueue_job(db, world, device_id=worker_b.device_id)
    foreign = enqueue_job(db, make_world(db))

    seen = {r["id"] for r in db.as_role(device_claims(worker_a, world.workspace_id), "SELECT id FROM public.jobs")}
    assert seen == {unpinned, pinned_a}
    assert pinned_b not in seen and foreign not in seen
    # Device tokens grant no human privileges at all.
    assert db.as_role(device_claims(worker_a, world.workspace_id), "SELECT * FROM public.devices") == []
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(device_claims(worker_a, world.workspace_id),
                   "INSERT INTO public.jobs (workspace_id, job_type) VALUES ($1, 'RENDER')",
                   world.workspace_id, method="execute")
    # A revoked device loses Realtime visibility immediately, even with an unexpired token.
    db.execute("UPDATE public.devices SET revoked_at = now() WHERE id = $1", worker_a.device_id)
    assert db.as_role(device_claims(worker_a, world.workspace_id), "SELECT id FROM public.jobs") == []


def test_revocation_is_permanent(db, client, world):
    worker = pair_worker(client, world)
    db.as_role(user_claims(world.admin_id), "UPDATE public.devices SET revoked_at = now() WHERE id = $1",
               worker.device_id, method="execute")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("UPDATE public.devices SET revoked_at = NULL WHERE id = $1", worker.device_id)


def test_publish_intent_cannot_advance_without_hash_bound_approval(db, world):
    insert = ("INSERT INTO public.publish_intents (workspace_id, clip_id, platform, destination_ref, state, "
              "idempotency_key) VALUES ($1, 'dQw4w9WgXcQ_c1', 'youtube', 'channel-1', $2, $3)")
    for state in ("APPROVED", "PUBLISHING", "PUBLISHED", "RECONCILE_REQUIRED"):
        with pytest.raises(asyncpg.CheckViolationError):
            db.execute(insert, world.workspace_id, state, f"intent-key-{state}-0001")
    db.execute(insert, world.workspace_id, "REVIEW_REQUIRED", "intent-key-review-0001")


def test_preview_table_rejects_full_resolution_masters(db, client, world):
    job_id = enqueue_job(db, world)
    with pytest.raises(asyncpg.CheckViolationError):
        db.execute(
            "INSERT INTO public.previews (workspace_id, job_id, clip_id, kind, object_path, content_type, byte_size, "
            "width, height, duration_s, sha256) VALUES ($1, $2, 'v_c1', 'video', 'p/1.mp4', 'video/mp4', 50000000, "
            "1080, 1920, 45, $3)", world.workspace_id, job_id, "e" * 64)


def test_audit_chain_is_append_only_and_tamper_evident(client, db, world):
    pair_worker(client, world, "NODE-A")
    pair_worker(client, world, "NODE-B")
    rows = db.fetch("SELECT seq, prev_hash, hash FROM public.audit_events WHERE workspace_id = $1 ORDER BY seq",
                    world.workspace_id)
    assert [r["seq"] for r in rows] == [1, 2, 3, 4]
    assert rows[0]["prev_hash"] == "0" * 64
    assert all(rows[i]["prev_hash"] == rows[i - 1]["hash"] for i in range(1, len(rows)))
    verdict = db.fetchrow("SELECT * FROM public.ytc_verify_audit_chain($1)", world.workspace_id)
    assert verdict["valid"] is True and verdict["checked"] == 4

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("UPDATE public.audit_events SET payload = '{}' WHERE workspace_id = $1", world.workspace_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("DELETE FROM public.audit_events WHERE workspace_id = $1", world.workspace_id)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.execute("TRUNCATE public.audit_events")

    # A superuser bypassing the triggers still cannot hide the edit from verification.
    async def tamper(conn):
        async with conn.transaction():
            await conn.execute("ALTER TABLE public.audit_events DISABLE TRIGGER audit_no_update")
            await conn.execute("UPDATE public.audit_events SET payload = '{\"hostname\": \"EVIL\"}' "
                               "WHERE workspace_id = $1 AND seq = 2", world.workspace_id)
            await conn.execute("ALTER TABLE public.audit_events ENABLE TRIGGER audit_no_update")
    db.run(tamper)
    verdict = db.fetchrow("SELECT * FROM public.ytc_verify_audit_chain($1)", world.workspace_id)
    assert verdict["valid"] is False and verdict["first_invalid_seq"] == 2


def test_audit_trail_is_admin_only_for_clients(client, db, world):
    pair_worker(client, world)
    assert db.as_role(user_claims(world.viewer_id), "SELECT * FROM public.audit_events") == []
    assert len(db.as_role(user_claims(world.admin_id), "SELECT * FROM public.audit_events")) == 2
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        db.as_role(user_claims(world.owner_id), "SELECT * FROM public.ytc_verify_audit_chain($1)", world.workspace_id)


def test_supabase_integrations_were_wired(db):
    assert db.fetchval("SELECT count(*) FROM pg_publication_tables WHERE pubname = 'supabase_realtime' "
                       "AND schemaname = 'public' AND tablename = 'jobs'") == 1
    bucket = db.fetchrow("SELECT public, file_size_limit, allowed_mime_types FROM storage.buckets WHERE id = 'previews'")
    assert bucket["public"] is False and bucket["file_size_limit"] == 2621440
    assert sorted(bucket["allowed_mime_types"]) == ["image/webp", "video/mp4"]


def test_migration_runner_is_idempotent_and_detects_drift(pg_dsn, tmp_path):
    import asyncio

    from cloud_api.migrate import MIGRATIONS_DIR, MigrationError, apply_migrations

    assert asyncio.run(apply_migrations(pg_dsn)) == []
    drifted = tmp_path / "migrations"
    drifted.mkdir()
    original = (MIGRATIONS_DIR / "001_initial_schema.sql").read_text(encoding="utf-8")
    (drifted / "001_initial_schema.sql").write_text(original + "\n-- edited\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="modified after being applied"):
        asyncio.run(apply_migrations(pg_dsn, drifted))
