"""Pure-ASGI admission middleware: request ids, payload caps, content-type and security headers."""

from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Awaitable, Callable, MutableMapping

logger = logging.getLogger("ytc.cloud.http")

Scope = MutableMapping[str, object]
Message = MutableMapping[str, object]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

DEFAULT_BODY_LIMIT = 64 * 1024
SYNC_BODY_LIMIT = 256 * 1024

_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"strict-transport-security", b"max-age=31536000; includeSubDomains"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
]


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):  # type: ignore[union-attr]
        if key == name:
            return value.decode("latin-1")
    return None


async def _send_error(send: Send, status: int, code: str, message: str, request_id: str) -> None:
    body = json.dumps({"error": {"code": code, "message": message, "request_id": request_id}}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"x-request-id", request_id.encode()),
                *_SECURITY_HEADERS,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class AdmissionMiddleware:
    """Layer 2 of the admission pipeline (08 §1): protocol and payload inspection.

    * Assigns an ``X-Request-ID`` to every request.
    * Caps request bodies (64 KiB default, 256 KiB for the sync batch) *before*
      the application sees a single byte, and replays the buffered body.
    * Rejects non-JSON bodies on mutating requests (no multipart, ever).
    * Adds hardened response headers and a redacted access log line.
    """

    def __init__(self, app: ASGIApp, *, body_limits: dict[str, int] | None = None) -> None:
        self.app = app
        self.body_limits = body_limits or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_id = secrets.token_hex(8)
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id  # type: ignore[index]
        started = time.perf_counter()
        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        limit = self.body_limits.get(path, DEFAULT_BODY_LIMIT)
        status_holder = {"status": 0}

        if method in ("POST", "PUT", "PATCH", "DELETE"):
            declared = _header(scope, b"content-length")
            if declared is not None:
                try:
                    if int(declared) > limit:
                        await _send_error(send, 413, "PAYLOAD_TOO_LARGE", f"Body exceeds {limit} bytes", request_id)
                        self._log(method, path, 413, started, request_id)
                        return
                except ValueError:
                    await _send_error(send, 400, "VALIDATION_FAILED", "Invalid Content-Length", request_id)
                    self._log(method, path, 400, started, request_id)
                    return

            chunks: list[bytes] = []
            total = 0
            more = True
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"") or b""
                total += len(chunk)  # type: ignore[arg-type]
                if total > limit:
                    await _send_error(send, 413, "PAYLOAD_TOO_LARGE", f"Body exceeds {limit} bytes", request_id)
                    self._log(method, path, 413, started, request_id)
                    return
                chunks.append(chunk)  # type: ignore[arg-type]
                more = bool(message.get("more_body", False))
            body = b"".join(chunks)

            if body:
                content_type = (_header(scope, b"content-type") or "").split(";")[0].strip().lower()
                if content_type != "application/json":
                    await _send_error(send, 415, "UNSUPPORTED_MEDIA_TYPE", "Only application/json is accepted", request_id)
                    self._log(method, path, 415, started, request_id)
                    return

            replayed = False

            async def replay_receive() -> Message:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            downstream_receive: Receive = replay_receive
        else:
            downstream_receive = receive

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = int(message["status"])  # type: ignore[arg-type]
                headers = list(message.get("headers", []))  # type: ignore[arg-type]
                present = {k.lower() for k, _ in headers}
                headers.extend(h for h in _SECURITY_HEADERS if h[0] not in present)
                headers.append((b"x-request-id", request_id.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, downstream_receive, send_wrapper)
        finally:
            self._log(method, path, status_holder["status"] or 500, started, request_id)

    @staticmethod
    def _log(method: str, path: str, status: int, started: float, request_id: str) -> None:
        # Query strings are deliberately never logged.
        logger.info(
            "%s %s -> %d (%.1f ms) rid=%s", method, path, status, (time.perf_counter() - started) * 1000, request_id
        )
