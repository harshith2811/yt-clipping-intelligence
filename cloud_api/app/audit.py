"""Append-only audit trail writer. Hash chaining is computed inside Postgres (see migration)."""

from __future__ import annotations

from typing import Any, Literal, Optional
from uuid import UUID

import asyncpg

ActorType = Literal["user", "device", "system"]


async def append(
    conn: asyncpg.Connection,
    *,
    workspace_id: UUID,
    actor_type: ActorType,
    actor_id: Optional[str],
    event_type: str,
    payload: Optional[dict[str, Any]] = None,
) -> int:
    """Append one event inside the caller's transaction and return its chain sequence number."""
    return await conn.fetchval(
        """
        INSERT INTO public.audit_events (workspace_id, actor_type, actor_id, event_type, payload, seq, prev_hash, hash)
        VALUES ($1, $2, $3, $4, $5, 0, repeat('0', 64), repeat('0', 64))
        RETURNING seq
        """,
        workspace_id, actor_type, actor_id, event_type, payload or {},
    )
