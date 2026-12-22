"""Mints short-lived Supabase Realtime credentials for paired devices.

The JWT is signed with the project's Supabase JWT secret and carries
``ytc_kind=device``. RLS policy ``jobs_device_read`` lets such a token observe
only its own workspace's unpinned jobs and jobs pinned to that device; every
other policy (``ytc_has_role``) explicitly refuses device tokens.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

import jwt

from ytc_protocol.worker_protocol import RealtimeGrant

from .config import Settings

DEVICE_TOKEN_ISSUER = "ytc-cloud"


def realtime_websocket_url(supabase_url: str) -> str:
    if supabase_url.startswith("https://"):
        base = "wss://" + supabase_url[len("https://"):]
    elif supabase_url.startswith("http://"):
        base = "ws://" + supabase_url[len("http://"):]
    else:
        raise ValueError("SUPABASE_URL must be an http(s) URL")
    return f"{base}/realtime/v1/websocket"


def mint_device_realtime_grant(settings: Settings, device_id: UUID, workspace_id: UUID) -> Optional[RealtimeGrant]:
    """Return a grant, or ``None`` when Realtime is not configured (worker falls back to polling)."""
    if not settings.realtime_configured:
        return None
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expires = now + timedelta(seconds=settings.realtime_token_ttl_seconds)
    claims = {
        "iss": DEVICE_TOKEN_ISSUER,
        "sub": str(device_id),
        "aud": settings.supabase_jwt_audience,
        "role": "authenticated",
        "iat": int(now.timestamp()),
        "exp": int(expires.timestamp()),
        "ytc_kind": "device",
        "device_id": str(device_id),
        "workspace_id": str(workspace_id),
    }
    token = jwt.encode(claims, settings.supabase_jwt_secret, algorithm="HS256")  # type: ignore[arg-type]
    return RealtimeGrant(
        url=realtime_websocket_url(settings.supabase_url),  # type: ignore[arg-type]
        access_token=token,
        expires_at=expires,
        # Workspace filter + RLS yields both device-pinned and unpinned jobs.
        topic=f"realtime:public:jobs:workspace_id=eq.{workspace_id}",
        filter=f"workspace_id=eq.{workspace_id}",
        apikey=settings.supabase_anon_key,  # type: ignore[arg-type]
    )
