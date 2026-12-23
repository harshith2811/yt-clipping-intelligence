"""Log redaction (Invariant 7): tokens, JWTs, pairing codes and signed-URL secrets never reach logs."""

from __future__ import annotations

import logging
import re
import sys

_REDACTED = "[REDACTED]"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Device bearer tokens: ytw1.<device hex>.<secret>
    (re.compile(r"ytw1\.[0-9a-f]{32}\.[A-Za-z0-9_-]{20,}"), _REDACTED),
    # Any JWT (header.payload.signature, base64url).
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), _REDACTED),
    # Credential-bearing headers / key-value pairs.
    (
        re.compile(
            r"(?i)\b(authorization|x-worker-token|x-api-key|apikey|cookie|set-cookie|service_role_key|password)"
            r"(\"?\s*[:=]\s*\"?)(bearer\s+)?[^\s\",;]+"
        ),
        r"\1\2" + _REDACTED,
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + _REDACTED),
    # Signed URL / resumable-upload secrets in query strings.
    (re.compile(r"(?i)([?&](?:token|sig|signature|upload_id|access_token|key)=)[^&\s\"']+"), r"\1" + _REDACTED),
    # One-time pairing codes.
    (re.compile(r"\bPAIR-[A-Z0-9]{6}\b"), "PAIR-" + _REDACTED),
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Formats the full record (message *and* traceback) and then scrubs secrets."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def configure_logging(level: int = logging.INFO) -> None:
    formatter = RedactingFormatter(_FORMAT)
    root = logging.getLogger()
    if not any(isinstance(h.formatter, RedactingFormatter) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(formatter)
        root.addHandler(handler)
    for handler in root.handlers:
        handler.setFormatter(formatter)
    root.setLevel(level)
    # Uvicorn installs its own handlers; route them through the redacting formatter too.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(formatter)
