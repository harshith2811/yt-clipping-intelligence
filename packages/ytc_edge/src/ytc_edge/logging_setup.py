"""Edge log redaction: no token, pairing code or signed URL ever reaches a log (Invariant 7)."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

_REDACTED = "[REDACTED]"
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"ytw1\.[0-9a-f]{32}\.[A-Za-z0-9_-]{20,}"), _REDACTED),
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), _REDACTED),
    (re.compile(r"\b(?:ya29\.|1//0|EAA|IGQ)[A-Za-z0-9_-]{8,}"), _REDACTED),
    (re.compile(r"(?i)\b(authorization|x-worker-token|x-goog-api-key|x-api-key|apikey|cookie|password|"
                r"(?:access|refresh)_token|client_secret)(\"?'?\s*[:=]\s*\"?'?)(bearer\s+|oauth\s+)?[^\s\",;&']+"),
     r"\1\2" + _REDACTED),
    (re.compile(r"(?i)\b(bearer|oauth)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + _REDACTED),
    (re.compile(r"(?i)([?&](?:token|sig|signature|upload_id|access_token|key|apikey)=)[^&\s\"']+"), r"\1" + _REDACTED),
    (re.compile(r"\bPAIR-[A-Z0-9]{6}\b"), "PAIR-" + _REDACTED),
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Scrubs the fully formatted record, including tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def configure_logging(level: int = logging.INFO, log_file: Optional[Path] = None) -> None:
    formatter = RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    # The scheduled task runs under pythonw.exe, where sys.stderr is None.
    if not root.handlers and sys.stderr is not None:
        root.addHandler(logging.StreamHandler(sys.stderr))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        root.addHandler(RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    for handler in root.handlers:
        handler.setFormatter(formatter)
    root.setLevel(level)
    # These log full request URLs at INFO; keep them quiet as well as redacted.
    for name in ("httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
