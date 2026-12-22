"""Shared publishing safety: approval verification and the zero-blind-retry state machine.

Local intent states (durable, in the edge database):

    INITIALIZING  nothing irreversible has been sent
    NOT_SENT      a previous attempt failed before anything irreversible; safe to retry
    UPLOADING     bytes or a publish call are in flight; the outcome is unknown until resolved
    PUBLISHED     the platform confirmed the post
    RECONCILE_REQUIRED  outcome unknown; only a status query or a human may move on
"""

from __future__ import annotations

import logging
from types import TracebackType
from typing import Any, Dict, Optional, Type

import httpx

from ytc_edge.files import sha256_file

logger = logging.getLogger("ytc.publishing")


class ApprovalHashMismatchError(Exception):
    """The local artifact is not the one a human approved (or nothing was approved)."""


class OutcomeUnknownError(Exception):
    """The platform may or may not have accepted the post. Never retry blindly."""

    def __init__(self, message: str, resumable_url: Optional[str] = None):
        super().__init__(message)
        self.outcome_unknown = True
        self.resumable_url = resumable_url


class NotSentError(Exception):
    """The attempt failed before anything could have been published."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


def compute_file_sha256(path: Any) -> str:
    return sha256_file(path)


def verify_approval(path: Any, approval_sha256: Optional[str]) -> str:
    """Return the file's SHA-256 after proving it equals the approved one."""
    if not approval_sha256:
        raise ApprovalHashMismatchError(
            "MANDATORY_APPROVAL_REQUIRED: publishing without a verified approval hash is forbidden")
    local = sha256_file(path)
    if local.lower() != approval_sha256.lower():
        raise ApprovalHashMismatchError(
            f"APPROVAL_HASH_MISMATCH: local artifact {local} is not the approved artifact {approval_sha256}")
    return local


def check_response(resp: httpx.Response, what: str, ok: tuple[int, ...] = (200, 201, 204)) -> httpx.Response:
    """For calls made *before* anything irreversible: any failure is definitely not a publish."""
    if resp.status_code not in ok:
        raise NotSentError(f"{what} failed: HTTP {resp.status_code}",
                           retryable=resp.status_code >= 500 or resp.status_code == 429)
    return resp


class PublishAttempt:
    """Context manager that guarantees every exit path leaves a truthful durable state."""

    def __init__(self, db: Any, *, intent_id: str, clip_id: str, platform: str, artifact_sha256: str,
                 metadata_hash: str = "") -> None:
        self._db, self._intent = db, intent_id
        self._sent = False
        self._resolved = False
        self._resumable_url: Optional[str] = None
        if db is not None:
            # Raises PublishStateConflict unless a new attempt is provably safe.
            db.record_publish_intent(intent_id=intent_id, clip_id=clip_id, platform=platform, state="INITIALIZING",
                                     artifact_sha256=artifact_sha256, metadata_hash=metadata_hash)

    def _set(self, state: str, detail: Optional[Dict[str, Any]] = None) -> None:
        if self._db is not None:
            self._db.update_publish_intent_state(self._intent, state, detail)

    def sending(self, **detail: Any) -> None:
        """Call immediately *before* the first byte or call that could make a post live."""
        self._sent = True
        self._resumable_url = detail.get("resumable_url")
        self._set("UPLOADING", detail)

    def published(self, provider_id: Optional[str]) -> None:
        self._resolved = True
        self._set("PUBLISHED", {"provider_id": provider_id})

    def refused(self, message: str) -> NotSentError:
        """The platform definitively rejected the post after we started sending."""
        self._resolved = True
        self._set("NOT_SENT")
        return NotSentError(message, retryable=False)

    def __enter__(self) -> "PublishAttempt":
        return self

    def __exit__(self, kind: Optional[Type[BaseException]], exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> None:
        if self._resolved:
            return
        if not self._sent:
            self._set("NOT_SENT")
            if isinstance(exc, httpx.HTTPError):
                raise NotSentError(f"network error before sending: {type(exc).__name__}", retryable=True) from exc
            return
        # Includes cancellation, crashes in our own code, and every transport error.
        self._set("RECONCILE_REQUIRED")
        if isinstance(exc, httpx.HTTPError):
            raise OutcomeUnknownError(
                f"{type(exc).__name__} after sending began; RECONCILE_REQUIRED to prevent a duplicate post",
                self._resumable_url) from exc
