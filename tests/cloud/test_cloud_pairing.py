"""Integration tests: zero-state pairing handshake against real PostgreSQL."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import jwt

from cloud_api.app.ratelimit import TokenBucketLimiter
from ytc_cloud_testkit import (
    JWT_SECRET,
    WorkerIdentity,
    make_world,
    pair_worker,
    start_pairing,
    user_jwt,
)


def test_pairing_happy_path_issues_sealed_token_and_hash_only_storage(client, db, world):
    code = start_pairing(client, world.admin_id, world.workspace_id)
    assert code.startswith("PAIR-") and len(code) == 11
    # Only an HMAC of the code is stored.
    assert db.fetchval("SELECT count(*) FROM private.pairing_sessions WHERE workspace_id = $1",
                       world.workspace_id) == 1
    assert db.fetchval("SELECT count(*) FROM private.pairing_sessions WHERE code_hash = $1",
                       code.encode()) == 0

    worker = WorkerIdentity.generate()
    resp = client.post("/api/v1/worker/pair", json=worker.pair_request(code))
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["assigned_profile"] == "balanced"  # GTX 1650, 4 GB, NVENC
    assert body["sync_endpoint"].endswith("/api/v1/worker/sync")
    assert "device_token" not in body and "ytw1." not in resp.text  # token only travels sealed
    worker.accept(body)
    assert worker.token.startswith(f"ytw1.{worker.device_id.hex}.")

    stored = db.fetchval("SELECT token_hash FROM private.device_credentials WHERE device_id = $1", worker.device_id)
    import base64

    secret = base64.urlsafe_b64decode(worker.token.split(".")[2] + "=")
    assert bytes(stored) == hashlib.sha256(secret).digest()

    device = db.fetchrow("SELECT hostname, assigned_profile, revoked_at FROM public.devices WHERE id = $1",
                         worker.device_id)
    assert device["hostname"] == "DESKTOP-GTX1650" and device["revoked_at"] is None

    # The realtime grant is a device-scoped JWT that can never pass as a user session.
    claims = jwt.decode(body["realtime"]["access_token"], JWT_SECRET, algorithms=["HS256"], audience="authenticated")
    assert claims["ytc_kind"] == "device" and claims["device_id"] == str(worker.device_id)
    assert body["realtime"]["topic"] == f"realtime:public:jobs:workspace_id=eq.{world.workspace_id}"
    denied = client.post("/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)},
                         headers={"Authorization": f"Bearer {body['realtime']['access_token']}"})
    assert denied.status_code == 401

    events = [r["event_type"] for r in db.fetch(
        "SELECT event_type FROM public.audit_events WHERE workspace_id = $1 ORDER BY seq", world.workspace_id)]
    assert events == ["PAIRING_STARTED", "DEVICE_PAIRED"]


def test_code_is_single_use_for_other_identities(client, world):
    code = start_pairing(client, world.owner_id, world.workspace_id)
    first = WorkerIdentity.generate("NODE-A")
    assert client.post("/api/v1/worker/pair", json=first.pair_request(code)).status_code == 201
    second = WorkerIdentity.generate("NODE-B")
    resp = client.post("/api/v1/worker/pair", json=second.pair_request(code))
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "PAIRING_CODE_INVALID"


def test_retry_by_same_identity_rotates_token_and_revokes_old(client, db, world):
    code = start_pairing(client, world.owner_id, world.workspace_id)
    worker = WorkerIdentity.generate()
    first = client.post("/api/v1/worker/pair", json=worker.pair_request(code))
    worker.accept(first.json())
    old_token = worker.token

    # Response "lost": the worker retries with the same identity and code.
    retry = client.post("/api/v1/worker/pair", json=worker.pair_request(code))
    assert retry.status_code == 201, retry.text
    worker.accept(retry.json())
    assert worker.token != old_token and retry.json()["device_id"] == first.json()["device_id"]

    body = worker.sync_body()
    assert client.post("/api/v1/worker/sync", json=body, headers=worker.headers()).status_code == 200
    stale = client.post("/api/v1/worker/sync", json=body,
                        headers={"X-Worker-Token": old_token, "Idempotency-Key": "idem-" + "x" * 20})
    assert stale.status_code == 401
    assert db.fetchval("SELECT count(*) FROM public.devices WHERE workspace_id = $1", world.workspace_id) == 1


def test_expired_code_is_rejected(client, db, world):
    code = start_pairing(client, world.owner_id, world.workspace_id)
    db.execute("UPDATE private.pairing_sessions SET created_at = now() - interval '20 minutes', "
               "expires_at = now() - interval '5 minutes' WHERE workspace_id = $1", world.workspace_id)
    resp = client.post("/api/v1/worker/pair", json=WorkerIdentity.generate().pair_request(code))
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "PAIRING_CODE_INVALID"


def test_bad_signature_and_clock_skew_are_rejected(client, world):
    code = start_pairing(client, world.owner_id, world.workspace_id)
    worker = WorkerIdentity.generate()
    bad = client.post("/api/v1/worker/pair", json=worker.pair_request(code, tamper=True))
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "PAIRING_SIGNATURE_INVALID"
    skewed = client.post("/api/v1/worker/pair", json=worker.pair_request(
        code, client_time=datetime.now(timezone.utc) - timedelta(hours=1)))
    assert skewed.status_code == 400 and skewed.json()["error"]["code"] == "CLOCK_SKEW"
    # Neither failure consumed the code.
    assert client.post("/api/v1/worker/pair", json=worker.pair_request(code)).status_code == 201


def test_unknown_code_is_rejected(client, world):
    resp = client.post("/api/v1/worker/pair", json=WorkerIdentity.generate().pair_request("PAIR-ZZZZZZ"))
    assert resp.status_code == 401


def test_only_admins_can_start_pairing(client, world):
    for user in (world.editor_id, world.viewer_id, world.outsider_id):
        resp = client.post("/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)},
                           headers={"Authorization": f"Bearer {user_jwt(user)}"})
        assert resp.status_code == 403, user
    no_auth = client.post("/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)})
    assert no_auth.status_code == 401
    expired = client.post("/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)},
                          headers={"Authorization": f"Bearer {user_jwt(world.owner_id, minutes=-5)}"})
    assert expired.status_code == 401
    forged = jwt.encode({"sub": str(world.owner_id), "role": "authenticated", "aud": "authenticated",
                         "exp": 4102444800}, "attacker-controlled-secret-0123456789abcdef", algorithm="HS256")
    assert client.post("/api/v1/devices/pair/start", json={"workspace_id": str(world.workspace_id)},
                       headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_device_limit_is_enforced(client, db):
    world = make_world(db, max_devices=1)
    pair_worker(client, world, "NODE-ONE")
    code = start_pairing(client, world.owner_id, world.workspace_id)
    resp = client.post("/api/v1/worker/pair", json=WorkerIdentity.generate("NODE-TWO").pair_request(code))
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "DEVICE_LIMIT_REACHED"


def test_identity_key_cannot_hop_workspaces(client, db, world):
    worker = pair_worker(client, world)
    other = make_world(db)
    code = start_pairing(client, other.owner_id, other.workspace_id)
    hop = WorkerIdentity(worker.identity_key, worker.box_key, worker.hostname)
    resp = client.post("/api/v1/worker/pair", json=hop.pair_request(code))
    assert resp.status_code == 403


def test_revoked_device_is_locked_out(client, db, world):
    worker = pair_worker(client, world)
    db.execute("UPDATE public.devices SET revoked_at = now() WHERE id = $1", worker.device_id)
    resp = client.post("/api/v1/worker/sync", json=worker.sync_body(), headers=worker.headers())
    assert resp.status_code == 401


def test_pairing_attempts_are_rate_limited_per_ip(app_factory, db, world):
    client = app_factory()
    client.app.state.limiters.pairing_ip = TokenBucketLimiter(5, 5 / 600)
    statuses = [client.post("/api/v1/worker/pair",
                            json=WorkerIdentity.generate().pair_request("PAIR-ZZZZZZ")).status_code
                for _ in range(6)]
    assert statuses[:5] == [401] * 5
    assert statuses[5] == 429


def test_malformed_tokens_are_rejected_uniformly(client, world):
    worker = pair_worker(client, world)
    body = worker.sync_body()
    mid = len(worker.token) - 10
    flipped = worker.token[:mid] + ("A" if worker.token[mid] != "A" else "B") + worker.token[mid + 1:]
    last = worker.token[-1]
    # Same decoded secret, non-canonical final character (its 2 padding bits differ).
    non_canonical = worker.token[:-1] + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"[
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_".index(last) + 1]
    for token in ("", "garbage", f"ytw1.{uuid.uuid4().hex}.{'A' * 43}", flipped, non_canonical):
        resp = client.post("/api/v1/worker/sync", json=body,
                           headers={"X-Worker-Token": token, "Idempotency-Key": "idem-" + "y" * 20})
        assert resp.status_code == 401
        assert resp.json()["error"]["message"] == "Invalid worker token"
