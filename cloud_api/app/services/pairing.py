"""Zero-state device pairing (10_ZERO_STATE_ONBOARDING_AND_PAIRING.md §6).

1. A workspace admin starts a session -> single-use ``PAIR-XXXXXX`` code, 15-minute TTL.
   Only an HMAC of the code is stored.
2. The workstation proves possession of its Ed25519 identity key by signing the
   canonical pairing message, and supplies an X25519 key for token delivery.
3. The cloud consumes the code, registers the device, mints a 256-bit token
   (persisting only its SHA-256), and returns it sealed to the X25519 key.

A lost response is recoverable: retrying with the *same* identity key within the
code's lifetime rotates the token instead of failing.
"""

from __future__ import annotations

import logging
from typing import Optional
from datetime import datetime, timezone
from uuid import UUID

import asyncpg

from ytc_protocol import pairing_crypto
from ytc_protocol.worker_protocol import (
    ApiErrorCode,
    HardwareProfile,
    PairStartResponse,
    VideoEncoder,
    WorkerPairRequest,
    WorkerPairResponse,
    WorkerProfile,
)

from .. import audit
from ..auth import UserPrincipal
from ..config import Settings
from ..errors import ApiError, forbidden, quota_exceeded
from ..realtime import mint_device_realtime_grant
from ..security import constant_time_equals, generate_pairing_code, hash_pairing_code, mint_device_token

logger = logging.getLogger("ytc.cloud.pairing")

def _invalid_code() -> ApiError:
    return ApiError(401, ApiErrorCode.PAIRING_CODE_INVALID, "Pairing code is invalid, expired or already used")


def assign_profile(hw: HardwareProfile) -> WorkerProfile:
    """Hardware doctor decision tree (doc 10 §4), evaluated server-side for the record."""
    if hw.encoder_supported == VideoEncoder.H264_VIDEOTOOLBOX:
        return WorkerProfile.APPLE_SILICON
    if hw.ram_gb < 8:
        return WorkerProfile.MINIMAL
    if hw.encoder_supported == VideoEncoder.H264_NVENC:
        # A "4 GB" card such as the GTX 1650 reports 4096 MiB; allow driver-reserved slack.
        return WorkerProfile.BALANCED if (hw.vram_mb or 0) >= 3800 else WorkerProfile.HYBRID_LOW_VRAM
    if hw.os.lower().startswith("linux"):
        return WorkerProfile.LINUX_CPU
    if hw.cpu_threads is not None and hw.cpu_threads < 4:
        return WorkerProfile.MINIMAL
    return WorkerProfile.ECO_CPU


async def start_pairing(
    conn: asyncpg.Connection, settings: Settings, user: UserPrincipal, workspace_id: Optional[UUID]
) -> PairStartResponse:
    async with conn.transaction():
        if workspace_id is None:
            managed = await conn.fetch(
                "SELECT workspace_id FROM public.memberships WHERE user_id = $1 AND role IN ('owner', 'admin') LIMIT 2",
                user.user_id,
            )
            if not managed:
                raise forbidden("Only workspace owners and admins can connect compute nodes")
            if len(managed) > 1:
                raise ApiError(400, ApiErrorCode.VALIDATION_FAILED, "workspace_id is required: you manage several workspaces")
            workspace_id = managed[0]["workspace_id"]
        role = await conn.fetchval(
            "SELECT role FROM public.memberships WHERE workspace_id = $1 AND user_id = $2",
            workspace_id, user.user_id,
        )
        if role not in ("owner", "admin"):
            raise forbidden("Only workspace owners and admins can connect compute nodes")

        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('ytc:pairing:' || $1::uuid::text, 0))", workspace_id
        )
        open_sessions = await conn.fetchval(
            """
            SELECT count(*) FROM private.pairing_sessions
            WHERE workspace_id = $1 AND consumed_at IS NULL AND expires_at > now()
            """,
            workspace_id,
        )
        if open_sessions >= settings.max_open_pairing_sessions:
            raise quota_exceeded("Too many open pairing sessions; wait for one to expire")

        for _ in range(8):
            code = generate_pairing_code()
            expires_at = await conn.fetchval(
                """
                INSERT INTO private.pairing_sessions (workspace_id, code_hash, created_by, expires_at)
                VALUES ($1, $2, $3, now() + make_interval(secs => $4))
                ON CONFLICT (code_hash) DO NOTHING
                RETURNING expires_at
                """,
                workspace_id, hash_pairing_code(settings.pairing_pepper, code), user.user_id,
                float(settings.pairing_ttl_seconds),
            )
            if expires_at is not None:
                break
        else:  # pragma: no cover - 30^6 code space makes this practically unreachable
            raise ApiError(503, ApiErrorCode.INTERNAL_ERROR, "Could not allocate a unique pairing code")

        await audit.append(
            conn, workspace_id=workspace_id, actor_type="user", actor_id=str(user.user_id),
            event_type="PAIRING_STARTED", payload={"expires_at": expires_at.isoformat()},
        )

    return PairStartResponse(
        pairing_code=code,
        expires_at=expires_at,
        api_base_url=settings.public_api_base_url,
        pair_command=f"ytc-edge pair --code {code} --api-url {settings.public_api_base_url}",
    )


def _verify_pair_request(settings: Settings, req: WorkerPairRequest) -> None:
    skew = abs((datetime.now(timezone.utc) - req.client_time).total_seconds())
    if skew > settings.max_clock_skew_seconds:
        raise ApiError(400, ApiErrorCode.CLOCK_SKEW, "Workstation clock differs from server time by more than "
                       f"{settings.max_clock_skew_seconds}s; sync the system clock and retry")
    try:
        pairing_crypto.load_x25519_public_key(req.box_public_key)
        pairing_crypto.verify_signature(req.public_key, req.signature, req.signing_message())
    except pairing_crypto.PairingCryptoError:
        raise ApiError(401, ApiErrorCode.PAIRING_SIGNATURE_INVALID, "Pairing proof-of-possession failed") from None


async def complete_pairing(
    conn: asyncpg.Connection, settings: Settings, req: WorkerPairRequest
) -> WorkerPairResponse:
    _verify_pair_request(settings, req)
    code_hash = hash_pairing_code(settings.pairing_pepper, req.pairing_code)
    profile = assign_profile(req.hardware_profile)
    hardware = req.hardware_profile.model_dump(mode="json")

    async with conn.transaction():
        session = await conn.fetchrow(
            """
            SELECT id, workspace_id, code_hash, created_by, expires_at, consumed_at,
                   consumed_device_id, consumed_public_key
            FROM private.pairing_sessions
            WHERE code_hash = $1
            FOR UPDATE
            """,
            code_hash,
        )
        if session is None or not constant_time_equals(bytes(session["code_hash"]), code_hash):
            raise _invalid_code()
        if session["expires_at"] <= datetime.now(timezone.utc):
            raise _invalid_code()
        workspace_id: UUID = session["workspace_id"]

        if session["consumed_at"] is not None:
            # Retry after a lost response: only the identity that consumed the code may recover.
            if not constant_time_equals(session["consumed_public_key"], req.public_key) or session["consumed_device_id"] is None:
                raise _invalid_code()
            device_id = session["consumed_device_id"]
            active = await conn.fetchval(
                "SELECT revoked_at IS NULL FROM public.devices WHERE id = $1", device_id
            )
            if not active:
                raise _invalid_code()
            event_type = "DEVICE_TOKEN_ROTATED"
        else:
            existing = await conn.fetchrow(
                "SELECT id, workspace_id, revoked_at FROM public.devices WHERE public_key = $1 FOR UPDATE",
                req.public_key,
            )
            if existing is not None:
                if existing["workspace_id"] != workspace_id or existing["revoked_at"] is not None:
                    raise forbidden("This identity key is already registered elsewhere; generate a new identity")
                device_id = existing["id"]
                event_type = "DEVICE_REPAIRED"
            else:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('ytc:devices:' || $1::uuid::text, 0))", workspace_id
                )
                active_devices, max_devices = await conn.fetchrow(
                    """
                    SELECT (SELECT count(*) FROM public.devices WHERE workspace_id = $1 AND revoked_at IS NULL),
                           (SELECT max_devices FROM public.workspaces WHERE id = $1)
                    """,
                    workspace_id,
                )
                if active_devices >= max_devices:
                    raise ApiError(403, ApiErrorCode.DEVICE_LIMIT_REACHED,
                                   f"Workspace already has {active_devices} active compute nodes")
                device_id = await conn.fetchval(
                    """
                    INSERT INTO public.devices
                        (workspace_id, hostname, public_key, hardware_profile, assigned_profile, worker_version, paired_by)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    RETURNING id
                    """,
                    workspace_id, req.hostname, req.public_key, hardware, profile.value,
                    req.worker_version, session["created_by"],
                )
                event_type = "DEVICE_PAIRED"

            await conn.execute(
                """
                UPDATE private.pairing_sessions
                SET consumed_at = now(), consumed_device_id = $2, consumed_public_key = $3
                WHERE id = $1
                """,
                session["id"], device_id, req.public_key,
            )

        await conn.execute(
            """
            UPDATE public.devices
            SET hostname = $2, hardware_profile = $3, assigned_profile = $4, worker_version = $5
            WHERE id = $1
            """,
            device_id, req.hostname, hardware, profile.value, req.worker_version,
        )
        token, token_hash = mint_device_token(device_id)
        await conn.execute(
            """
            INSERT INTO private.device_credentials (device_id, token_hash) VALUES ($1, $2)
            ON CONFLICT (device_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, issued_at = now()
            """,
            device_id, token_hash,
        )
        await audit.append(
            conn, workspace_id=workspace_id, actor_type="device", actor_id=str(device_id), event_type=event_type,
            payload={
                "hostname": req.hostname,
                "assigned_profile": profile.value,
                "hardware_fingerprint": req.hardware_profile.fingerprint(),
                "worker_version": req.worker_version,
            },
        )

    sealed = pairing_crypto.seal(req.box_public_key, token.encode("ascii"), associated_data=device_id.bytes)
    del token
    logger.info("device %s %s in workspace %s", device_id, event_type.lower(), workspace_id)
    return WorkerPairResponse(
        device_id=device_id,
        workspace_id=workspace_id,
        sealed_device_token=sealed,
        assigned_profile=profile,
        sync_endpoint=f"{settings.public_api_base_url}/api/v1/worker/sync",
        preview_grant_endpoint=f"{settings.public_api_base_url}/api/v1/worker/preview-grant",
        lease_ttl_seconds=settings.lease_ttl_seconds,
        realtime=mint_device_realtime_grant(settings, device_id, workspace_id),
    )
