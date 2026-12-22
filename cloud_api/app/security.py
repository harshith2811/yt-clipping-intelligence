"""Token minting, hashing and constant-time verification primitives (Invariants 4 & 6)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from typing import Optional
from uuid import UUID

from ytc_protocol.worker_protocol import PAIRING_ALPHABET

DEVICE_TOKEN_PREFIX = "ytw1"
_DEVICE_TOKEN_RE = re.compile(r"^ytw1\.([0-9a-f]{32})\.([A-Za-z0-9_-]{43})$")
#: Compared against when a device lookup misses, so hits and misses cost the same.
_DUMMY_HASH = hashlib.sha256(b"ytc-dummy-device-token").digest()


def constant_time_equals(a: bytes | str | None, b: bytes | str | None) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, str):
        a = a.encode("utf-8")
    if isinstance(b, str):
        b = b.encode("utf-8")
    if not a or not b:
        return False
    return hmac.compare_digest(a, b)


def mint_device_token(device_id: UUID) -> tuple[str, bytes]:
    """Return ``(token, sha256(secret))``. Only the digest is ever persisted."""
    secret = secrets.token_bytes(32)
    encoded = base64.urlsafe_b64encode(secret).rstrip(b"=").decode("ascii")
    return f"{DEVICE_TOKEN_PREFIX}.{device_id.hex}.{encoded}", hashlib.sha256(secret).digest()


def parse_device_token(token: Optional[str]) -> Optional[tuple[UUID, bytes]]:
    """Return ``(device_id, sha256(secret))`` for a well-formed token, else ``None``."""
    if not token or len(token) > 128:
        return None
    match = _DEVICE_TOKEN_RE.match(token)
    if not match:
        return None
    encoded = match.group(2)
    try:
        secret = base64.urlsafe_b64decode(encoded + "=")
    except ValueError:
        return None
    if len(secret) != 32:
        return None
    # Reject non-canonical spellings (the final char carries 2 ignored padding bits),
    # so every token has exactly one valid encoding.
    if not hmac.compare_digest(base64.urlsafe_b64encode(secret).rstrip(b"=").decode("ascii"), encoded):
        return None
    return UUID(hex=match.group(1)), hashlib.sha256(secret).digest()


def verify_device_secret(presented_hash: Optional[bytes], stored_hash: Optional[bytes]) -> bool:
    """Constant-time check that also burns a comparison when the device is unknown."""
    if stored_hash is None:
        hmac.compare_digest(presented_hash or _DUMMY_HASH, _DUMMY_HASH)
        return False
    return constant_time_equals(presented_hash, bytes(stored_hash))


def generate_pairing_code() -> str:
    return "PAIR-" + "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(6))


def hash_pairing_code(pepper: bytes, code: str) -> bytes:
    return hmac.new(pepper, code.encode("ascii"), hashlib.sha256).digest()


def request_fingerprint(method: str, path: str, principal: str, body: bytes) -> bytes:
    digest = hashlib.sha256()
    for part in (method.upper().encode(), path.encode(), principal.encode()):
        digest.update(part)
        digest.update(b"\x00")
    digest.update(body)
    return digest.digest()
