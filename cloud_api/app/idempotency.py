"""Replay shield (Invariant 5): Idempotency-Key + request fingerprint, durable for 24 h."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

import asyncpg
from starlette.requests import Request

from ytc_protocol.worker_protocol import IDEMPOTENCY_HEADER, IDEMPOTENCY_KEY_PATTERN, ApiErrorCode

from .errors import ApiError
from .security import constant_time_equals

_KEY_RE = re.compile(IDEMPOTENCY_KEY_PATTERN)


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]


def require_idempotency_key(request: Request) -> str:
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if not key:
        raise ApiError(400, ApiErrorCode.IDEMPOTENCY_KEY_REQUIRED, f"{IDEMPOTENCY_HEADER} header is required")
    if not _KEY_RE.match(key):
        raise ApiError(400, ApiErrorCode.VALIDATION_FAILED, f"{IDEMPOTENCY_HEADER} has an invalid format")
    return key


async def begin(conn: asyncpg.Connection, principal: str, key: str, fingerprint: bytes) -> Optional[StoredResponse]:
    """Reserve ``key`` inside the caller's transaction.

    Returns the stored response for an exact replay, ``None`` when the caller
    should execute the request, and raises ``IDEMPOTENCY_CONFLICT`` when the key
    was already used for a different payload. A concurrent duplicate blocks on
    the unique index until the first transaction commits or rolls back.
    """
    inserted = await conn.fetchval(
        """
        INSERT INTO private.api_idempotency (principal, idem_key, request_hash)
        VALUES ($1, $2, $3)
        ON CONFLICT (principal, idem_key) DO NOTHING
        RETURNING 1
        """,
        principal, key, fingerprint,
    )
    if inserted:
        return None
    row = await conn.fetchrow(
        "SELECT request_hash, status_code, response FROM private.api_idempotency WHERE principal = $1 AND idem_key = $2",
        principal, key,
    )
    if row is None or not constant_time_equals(bytes(row["request_hash"]), fingerprint):
        raise ApiError(409, ApiErrorCode.IDEMPOTENCY_CONFLICT, "Idempotency-Key was already used with a different payload")
    if row["response"] is None or row["status_code"] is None:
        raise ApiError(409, ApiErrorCode.IDEMPOTENCY_CONFLICT, "Original request with this key is still in flight")
    return StoredResponse(status_code=row["status_code"], body=row["response"])


async def complete(conn: asyncpg.Connection, principal: str, key: str, status_code: int, body: dict[str, Any]) -> None:
    await conn.execute(
        "UPDATE private.api_idempotency SET status_code = $3, response = $4 WHERE principal = $1 AND idem_key = $2",
        principal, key, status_code, body,
    )
