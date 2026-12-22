"""Layer-3 identity verification for humans (Supabase JWT) and edge devices (X-Worker-Token)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from uuid import UUID

import anyio
import asyncpg
import jwt
from starlette.requests import Request

from ytc_protocol.worker_protocol import WORKER_TOKEN_HEADER

from .config import Settings
from .errors import unauthenticated
from .security import parse_device_token, verify_device_secret

logger = logging.getLogger("ytc.cloud.auth")

_ASYMMETRIC_ALGS = ("ES256", "RS256", "EdDSA")


@dataclass(frozen=True)
class UserPrincipal:
    user_id: UUID

    @property
    def principal_key(self) -> str:
        return f"user:{self.user_id}"


@dataclass(frozen=True)
class DevicePrincipal:
    device_id: UUID
    workspace_id: UUID
    hostname: str

    @property
    def principal_key(self) -> str:
        return f"device:{self.device_id}"


@lru_cache(maxsize=4)
def _jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, timeout=5)


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise unauthenticated()
    return token.strip()


async def authenticate_user(request: Request, settings: Settings) -> UserPrincipal:
    """Verify a Supabase Auth access token (legacy HS256 secret or asymmetric JWKS keys)."""
    token = _bearer(request)
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise unauthenticated("Malformed access token") from None
    alg = header.get("alg")
    options = {"require": ["exp", "sub", "aud"]}
    try:
        claims: dict[str, Any]
        if alg == "HS256" and settings.supabase_jwt_secret:
            claims = jwt.decode(
                token, settings.supabase_jwt_secret, algorithms=["HS256"],
                audience=settings.supabase_jwt_audience, options=options, leeway=10,
            )
        elif alg in _ASYMMETRIC_ALGS and settings.supabase_url:
            client = _jwks_client(f"{settings.supabase_url}/auth/v1/.well-known/jwks.json")
            signing_key = await anyio.to_thread.run_sync(client.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token, signing_key.key, algorithms=[alg],
                audience=settings.supabase_jwt_audience, options=options, leeway=10,
            )
        else:
            raise unauthenticated("Unsupported access token algorithm")
    except jwt.PyJWTError:
        raise unauthenticated("Invalid or expired access token") from None

    # Device realtime tokens share the signing secret; they must never act as humans.
    if claims.get("ytc_kind") == "device" or claims.get("role") != "authenticated":
        raise unauthenticated("Token is not a user session")
    try:
        return UserPrincipal(user_id=UUID(str(claims["sub"])))
    except (KeyError, ValueError):
        raise unauthenticated("Invalid subject claim") from None


async def authenticate_device(request: Request, pool: asyncpg.Pool) -> DevicePrincipal:
    parsed = parse_device_token(request.headers.get(WORKER_TOKEN_HEADER))
    if parsed is None:
        # Burn an equivalent comparison so malformed and unknown tokens look alike.
        verify_device_secret(None, None)
        raise unauthenticated("Invalid worker token")
    device_id, presented_hash = parsed
    row = await pool.fetchrow(
        """
        SELECT d.id, d.workspace_id, d.hostname, d.revoked_at, c.token_hash
        FROM public.devices d
        JOIN private.device_credentials c ON c.device_id = d.id
        WHERE d.id = $1
        """,
        device_id,
    )
    stored = row["token_hash"] if row is not None else None
    if not verify_device_secret(presented_hash, stored) or row["revoked_at"] is not None:
        raise unauthenticated("Invalid worker token")
    return DevicePrincipal(device_id=row["id"], workspace_id=row["workspace_id"], hostname=row["hostname"])
