"""File system helpers and Windows lock resiliency (Architecture V3.1)."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

logger = logging.getLogger("ytc.edge.files")

F = TypeVar("F", bound=Callable[..., Any])

#: ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_LOCK_WINERRORS = (5, 32, 33)
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def validate_safe_name(name: str) -> str:
    """Accept a plain file name only: no separators, drives, streams, or reserved device names."""
    if (
        not isinstance(name, str)
        or not _SAFE_NAME_RE.match(name)
        or ".." in name
        or name.endswith(".")
        or name.split(".")[0].lower() in _RESERVED
    ):
        raise ValueError(f"Path traversal attempt or invalid filename detected: {name!r}")
    return name


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_lock_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    return winerror in _LOCK_WINERRORS or (winerror is None and isinstance(exc, PermissionError))


def retry_on_windows_file_lock(
    max_retries: int = 5,
    base_delay: float = 0.1,
    max_delay: float = 2.0,
) -> Callable[[F], F]:
    """Retry when antivirus or the indexer briefly locks a file; every other error propagates at once."""

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            delay = base_delay
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except OSError as exc:
                    if not is_lock_error(exc) or attempt == max_retries:
                        raise
                    pause = min(delay * random.uniform(0.8, 1.2), max_delay)
                    logger.warning("file locked in %s (attempt %d/%d), retrying in %.2fs",
                                   func.__name__, attempt + 1, max_retries, pause)
                    time.sleep(pause)
                    delay *= 2.0
            raise AssertionError("unreachable")

        return wrapper  # type: ignore[return-value]

    return decorator


@retry_on_windows_file_lock(max_retries=5, base_delay=0.1)
def atomic_promote(source: str | Path, target: str | Path) -> None:
    """Atomically replaces target with source using os.replace under lock retry."""
    dst = Path(target)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(Path(source), dst)
