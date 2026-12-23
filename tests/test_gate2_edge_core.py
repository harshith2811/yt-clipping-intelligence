"""Gate 2 Verification: Edge agent core, SSRF pre-socket firewall, outbox durability, and execution."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from ytc_edge.db import EdgeDatabase
from ytc_edge.executor import JobExecutor
from ytc_edge.router import BackendRouter
from ytc_edge.ssrf import (
    SSRFError,
    is_ip_blocked,
    parse_ip,
    resolve_and_validate_host,
    validate_url,
)
from ytc_edge.vault import decrypt_vault, encrypt_vault
from ytc_edge_testkit import make_executor, script_backend, spec, step, video_backend


# --------------------------------------------------------------------------- SSRF Tests


def test_ssrf_blocks_private_and_loopback_ips():
    # RFC 1918
    assert is_ip_blocked(parse_ip("10.0.0.1")) is True
    assert is_ip_blocked(parse_ip("172.16.5.4")) is True
    assert is_ip_blocked(parse_ip("192.168.1.100")) is True

    # Loopback
    assert is_ip_blocked(parse_ip("127.0.0.1")) is True
    assert is_ip_blocked(parse_ip("127.255.255.254")) is True
    assert is_ip_blocked(parse_ip("::1")) is True

    # Link-local & CGNAT
    assert is_ip_blocked(parse_ip("169.254.169.254")) is True
    assert is_ip_blocked(parse_ip("100.64.0.1")) is True

    # Benchmark & reserved
    assert is_ip_blocked(parse_ip("198.18.0.1")) is True
    assert is_ip_blocked(parse_ip("240.0.0.1")) is True

    # Public IPs should pass
    assert is_ip_blocked(parse_ip("8.8.8.8")) is False
    assert is_ip_blocked(parse_ip("1.1.1.1")) is False


def test_ssrf_ipv4_mapped_ipv6_and_decimal_literals():
    # IPv4-mapped IPv6 (::ffff:127.0.0.1)
    mapped_loopback = parse_ip("::ffff:127.0.0.1")
    assert is_ip_blocked(mapped_loopback) is True

    mapped_private = parse_ip("::ffff:192.168.1.1")
    assert is_ip_blocked(mapped_private) is True

    mapped_public = parse_ip("::ffff:8.8.8.8")
    assert is_ip_blocked(mapped_public) is False

    # Decimal integer IP literal (2130706433 == 127.0.0.1)
    with pytest.raises(SSRFError, match="Prohibited decimal IP"):
        resolve_and_validate_host("2130706433")


def test_ssrf_url_validation():
    # Private and loopback URLs
    with pytest.raises(SSRFError):
        validate_url("http://127.0.0.1:8080/secret")

    with pytest.raises(SSRFError):
        validate_url("http://localhost:5432")

    with pytest.raises(SSRFError):
        validate_url("http://169.254.169.254/latest/meta-data")

    # Unsupported schemes
    with pytest.raises(SSRFError, match="Unsupported URI scheme"):
        validate_url("file:///etc/passwd")

    with pytest.raises(SSRFError, match="Unsupported URI scheme"):
        validate_url("gopher://127.0.0.1:70")


# --------------------------------------------------------------------------- Vault Tests


def test_vault_encryption_roundtrip_and_tamper_detection():
    tokens = {
        "youtube": {"access_token": "ya29.xyz", "refresh_token": "1//abc"},
        "instagram": {"access_token": "IGQVJ...", "user_id": "12345678"},
    }
    passphrase = "SuperStrongCreatorPassword#2026!"

    # Encrypt
    vault_json = encrypt_vault(tokens, passphrase)
    assert "PBKDF2-HMAC-SHA256" in vault_json
    assert "600000" in vault_json

    # Decrypt
    decrypted = decrypt_vault(vault_json, passphrase)
    assert decrypted == tokens

    # Wrong passphrase fails
    with pytest.raises(ValueError, match="wrong passphrase or corrupted"):
        decrypt_vault(vault_json, "WrongPassword!")

    # Tampered ciphertext fails
    tampered_json = vault_json.replace('"ciphertext": "', '"ciphertext": "AAAA')
    with pytest.raises(ValueError):
        decrypt_vault(tampered_json, passphrase)


# --------------------------------------------------------------------------- Local DB & Outbox Tests


def test_edge_database_atomic_checkpoint_and_outbox(tmp_path):
    db_file = tmp_path / "edge_test.db"
    db = EdgeDatabase(db_file)

    job_id = str(uuid.uuid4())
    fence = 1

    # Commit progress
    eid = db.commit_stage_progress(
        job_id=job_id,
        fence=fence,
        stage="TRANSCRIBING",
        pct=45,
        message="Running faster-whisper",
        checkpoint_data={"segment": 12},
        seq=1,
    )
    assert eid.startswith("evt_")

    # Fetch unacked events
    unacked = db.fetch_unacked_events()
    assert len(unacked) == 1
    assert unacked[0]["event_id"] == eid
    assert unacked[0]["stage"] == "TRANSCRIBING"

    # Verify checkpoint retrieval
    ckpt = db.get_stage_checkpoint(job_id, "TRANSCRIBING")
    assert ckpt == {"segment": 12}
    all_ckpts = db.get_all_stage_checkpoints(job_id)
    assert "TRANSCRIBING" in all_ckpts

    # Ack event
    db.mark_events_acked([eid])
    assert len(db.fetch_unacked_events()) == 0


def test_doctor_profile_and_actionable_recommendations():
    """Verify doctor assigns a valid WorkerProfile and provides actionable recommendations."""
    from ytc_edge.doctor import diagnose, get_hardware_profile, pick_profile
    hw = get_hardware_profile()
    profile = pick_profile(hw)
    assert profile is not None

    diag = diagnose()
    assert "assigned_profile" in diag
    assert "recommendations" in diag
    assert len(diag["recommendations"]) >= 1


@pytest.mark.asyncio
async def test_sync_loop_reuses_idempotency_key_on_retry(tmp_path):
    """Verify that SyncLoop retains and reuses the exact same Idempotency-Key on retry."""
    import httpx
    from ytc_edge.sync import SyncLoop
    from ytc_protocol.worker_protocol import IDEMPOTENCY_HEADER

    db = EdgeDatabase(tmp_path / "edge.db")
    router = BackendRouter()
    executor = JobExecutor(db, router, workdir_root=tmp_path / "work")

    dev_id = uuid.uuid4()
    sync = SyncLoop(
        api_url="http://127.0.0.1:8000",
        device_id=dev_id,
        worker_token="ytw1.00000000000000000000000000000001.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        db=db,
        router=router,
        executor=executor,
    )

    captured_keys = []
    attempt = 0

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        captured_keys.append(request.headers.get(IDEMPOTENCY_HEADER.lower()))
        if attempt == 1:
            # First attempt fails with 503 Service Unavailable
            return httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE"}})
        # Second attempt succeeds
        from ytc_protocol.worker_protocol import WorkerSyncResponse
        resp = WorkerSyncResponse(
            server_time="2026-11-23T23:59:00Z",
            cursor="cur_1",
            next_sync_seconds=30,
            acked_event_ids=[],
            rejected_event_ids=[],
            rejections=[],
            leases=[],
            commands=[],
            claimed_jobs=[],
            policy_version="1.0",
        )
        return httpx.Response(200, json=resp.model_dump(mode="json"))

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        # Attempt 1: raises 503
        with pytest.raises(httpx.HTTPStatusError):
            await sync._perform_sync(client)

        # Attempt 2: retry should reuse the same idempotency key
        await sync._perform_sync(client)

    assert len(captured_keys) == 2
    assert captured_keys[0] is not None
    # Key must be identical across retry
    assert captured_keys[0] == captured_keys[1]
    # And cleared on success
    assert sync._pending_idempotency_key is None


def test_executor_skips_verified_steps_on_resumption(tmp_path):
    """A step whose artifacts are still intact is not run again."""
    log = tmp_path / "runs.log"
    backend = script_backend(tmp_path, "once", f"import sys;open(r'{log}','a').write('x');open(sys.argv[1],'w').write('d')",
                             outputs=["out.txt"], argv_tail=["{output}"])
    _, executor = make_executor(tmp_path, backend)
    job = str(uuid.uuid4())
    for fence in (1, 2):
        asyncio.run(executor.execute_job(job, fence, spec(step("a", "exec.command.once"))))
    assert log.read_text() == "x" and (tmp_path / "work" / job / "out.txt").is_file()


def test_real_command_execution_and_ffmpeg_render(tmp_path):
    """A real process followed by a real ffmpeg encode, verified and atomically promoted."""
    compute = script_backend(tmp_path, "compute", "import sys;open(sys.argv[1],'w').write('computed')",
                             outputs=["result.txt"], argv_tail=["{output}"])
    _, executor = make_executor(tmp_path, compute, video_backend())
    job = str(uuid.uuid4())
    job_spec = spec(step("compute", "exec.command.compute"),
                    step("render", "exec.command.render", {"params": {"clip_id": "test_clip_c1"}}, deps=["compute"]))
    artifacts = asyncio.run(executor.execute_job(job, 1, job_spec))
    assert [(a.clip_id, a.width, a.height) for a in artifacts] == [("test_clip_c1", 320, 240)]
    assert len(artifacts[0].sha256) == 64
    work = tmp_path / "work" / job
    assert (work / "test_clip_c1.mp4").is_file() and not list(work.glob("*.part"))
    assert asyncio.run(executor.execute_job(job, 2, job_spec)) == artifacts
