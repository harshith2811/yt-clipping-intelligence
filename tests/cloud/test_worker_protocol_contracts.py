"""Unit tests for the shared worker protocol contracts and pairing cryptography."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from pydantic import ValidationError

from yt_clipping.contracts import pairing_crypto
from yt_clipping.contracts.worker_protocol import (
    PREVIEW_VIDEO_MAX_BYTES,
    PreviewGrantRequest,
    WorkerCompletePayload,
    WorkerProgress,
    WorkerSyncRequest,
)
from ytc_cloud_testkit import DEFAULT_HARDWARE, WorkerIdentity

NOW = datetime.now(timezone.utc).isoformat()
JOB = str(uuid.uuid4())


def _sync(**overrides):
    body = {
        "protocol_version": 1, "device_id": str(uuid.uuid4()),
        "capacity": {"heavy_slots_free": 1, "free_disk_gb": 10},
        "heartbeat": {"worker_version": "3.1.0", "uptime_seconds": 1},
    }
    body.update(overrides)
    return WorkerSyncRequest.model_validate(body)


def test_event_discriminator_routes_progress_and_completion():
    req = _sync(events=[
        {"event_id": "evt_aaaaaaaa01", "job_id": JOB, "fence": 1, "seq": 0, "occurred_at": NOW,
         "type": "STAGE_PROGRESS", "stage": "RENDERING", "progress_percent": 10},
        {"event_id": "evt_aaaaaaaa02", "job_id": JOB, "fence": 1, "seq": 1, "occurred_at": NOW,
         "type": "JOB_SUCCEEDED", "artifacts": [{"clip_id": "dQw4w9WgXcQ_c1", "sha256": "a" * 64,
                                                 "duration_s": 42.0, "width": 1080, "height": 1920,
                                                 "byte_size": 9_000_000}]},
    ])
    assert isinstance(req.events[0], WorkerProgress)
    assert isinstance(req.events[1], WorkerCompletePayload)


def test_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        _sync(refresh_token="ya29.should-never-be-here")


def test_duplicate_event_ids_in_one_batch_are_rejected():
    ev = {"event_id": "evt_dupdupdup1", "job_id": JOB, "fence": 1, "seq": 0, "occurred_at": NOW,
          "type": "STAGE_PROGRESS", "stage": "RENDERING", "progress_percent": 10}
    with pytest.raises(ValidationError, match="duplicate event_id"):
        _sync(events=[ev, {**ev, "seq": 1}])


@pytest.mark.parametrize("clip_id", ["dQw4w9WgXcQ_c1", "abc_c12", "x-y_z_c0"])
def test_clip_id_accepts_deterministic_names(clip_id):
    PreviewGrantRequest(job_id=uuid.uuid4(), fence=1, clip_id=clip_id, kind="poster", content_type="image/webp",
                        byte_size=1000, width=720, height=1280, sha256="b" * 64)


@pytest.mark.parametrize("clip_id", ["clip1", "../etc/passwd_c1", "abc_c", "abc_cx", "abc_c1234", "a/b_c1"])
def test_clip_id_rejects_non_deterministic_names(clip_id):
    with pytest.raises(ValidationError):
        PreviewGrantRequest(job_id=uuid.uuid4(), fence=1, clip_id=clip_id, kind="poster",
                            content_type="image/webp", byte_size=1000, width=720, height=1280, sha256="b" * 64)


@pytest.mark.parametrize(
    "overrides",
    [
        {"width": 1080, "height": 1920},          # full-resolution master (Invariant 10)
        {"byte_size": PREVIEW_VIDEO_MAX_BYTES + 1},
        {"content_type": "image/webp"},           # wrong type for a video
        {"duration_s": None},
    ],
)
def test_preview_contract_blocks_non_proxy_media(overrides):
    base = dict(job_id=uuid.uuid4(), fence=1, clip_id="dQw4w9WgXcQ_c1", kind="video", content_type="video/mp4",
                byte_size=1_500_000, width=720, height=1280, duration_s=45.0, sha256="c" * 64)
    base.update(overrides)
    with pytest.raises(ValidationError):
        PreviewGrantRequest(**base)


def test_completion_consistency_rules():
    base = {"event_id": "evt_completion1", "job_id": JOB, "fence": 1, "seq": 3, "occurred_at": NOW}
    with pytest.raises(ValidationError):
        WorkerCompletePayload.model_validate({**base, "type": "JOB_FAILED"})  # needs error_code
    with pytest.raises(ValidationError):
        WorkerCompletePayload.model_validate({**base, "type": "JOB_BLOCKED"})  # needs blocked_reason
    WorkerCompletePayload.model_validate({**base, "type": "JOB_BLOCKED", "blocked_reason": "RESOURCE"})


def test_signing_message_is_deterministic_and_binds_hardware():
    worker = WorkerIdentity.generate()
    when = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
    a = worker.pair_request("PAIR-ABCDEF", client_time=when)
    b = worker.pair_request("PAIR-ABCDEF", client_time=when)
    from yt_clipping.contracts.worker_protocol import WorkerPairRequest

    ra, rb = WorkerPairRequest.model_validate(a), WorkerPairRequest.model_validate(b)
    assert ra.signing_message() == rb.signing_message()
    pairing_crypto.verify_signature(ra.public_key, ra.signature, ra.signing_message())
    changed = ra.model_copy(update={"hardware_profile": DEFAULT_HARDWARE.model_copy(update={"vram_mb": 8192})})
    with pytest.raises(pairing_crypto.PairingCryptoError):
        pairing_crypto.verify_signature(changed.public_key, changed.signature, changed.signing_message())


def test_sealed_token_roundtrip_and_tamper_detection():
    recipient = X25519PrivateKey.generate()
    pub = pairing_crypto.encode_public_key(recipient.public_key())
    aad = uuid.uuid4().bytes
    env = pairing_crypto.seal(pub, b"ytw1.secret", aad)
    assert pairing_crypto.open_sealed(recipient, env, aad) == b"ytw1.secret"

    with pytest.raises(pairing_crypto.PairingCryptoError):
        pairing_crypto.open_sealed(X25519PrivateKey.generate(), env, aad)  # wrong key
    with pytest.raises(pairing_crypto.PairingCryptoError):
        pairing_crypto.open_sealed(recipient, env, uuid.uuid4().bytes)  # different device binding
    flipped = env.ciphertext[:-4] + ("AAAA" if env.ciphertext[-4:] != "AAAA" else "BBBB")
    with pytest.raises(pairing_crypto.PairingCryptoError):
        pairing_crypto.open_sealed(recipient, env.model_copy(update={"ciphertext": flipped}), aad)


def test_ed25519_key_cannot_be_used_as_box_key():
    worker = WorkerIdentity.generate()
    with pytest.raises(pairing_crypto.PairingCryptoError):
        pairing_crypto.load_x25519_public_key(worker.public_key)
