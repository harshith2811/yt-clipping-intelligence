"""Source acquisition: yt-dlp for supported platforms, SSRF-safe HTTP for direct media.

Everything lands in a private ``*.part`` location, is proven to be real media, and is
only then atomically renamed, so an interrupted download can never be mistaken for a
finished one.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .files import atomic_promote
from .media import probe_media
from .procs import ProcessCancelled, run_process
from .ssrf import create_safe_client, validate_ytdlp_url, validate_url

logger = logging.getLogger("ytc.edge.ingest")

MAX_SOURCE_BYTES = 8 * 1024**3
MIN_FREE_BYTES = 2 * 1024**3

#: Platform pages are never fetched directly: only yt-dlp knows how to turn them into media.
YTDLP_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "twitch.tv", "vimeo.com")


class IngestError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def uses_ytdlp(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in YTDLP_HOSTS)


def _check_disk(directory: Path) -> None:
    if shutil.disk_usage(directory).free < MIN_FREE_BYTES:
        raise IngestError("DISK_FULL: less than 2 GB free on the work drive")


async def _download_direct(url: str, part: Path, cancelled: asyncio.Event, max_bytes: int) -> None:
    received = 0
    async with create_safe_client(timeout=60.0) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise IngestError(f"source returned HTTP {resp.status_code}",
                                  retryable=resp.status_code >= 500 or resp.status_code == 429)
            declared = int(resp.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise IngestError("source exceeds the maximum size", retryable=False)
            with open(part, "wb") as fh:
                async for chunk in resp.aiter_bytes(1024 * 1024):
                    if cancelled.is_set():
                        raise ProcessCancelled("cancelled while downloading")
                    received += len(chunk)
                    if received > max_bytes:
                        raise IngestError("source exceeds the maximum size", retryable=False)
                    await asyncio.to_thread(fh.write, chunk)
    if received == 0:
        raise IngestError("source download was empty")


async def _download_ytdlp(url: str, scratch: Path, cancelled: asyncio.Event, max_bytes: int, timeout: float) -> Path:
    argv = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-exec", "--no-progress", "--quiet",
        # The generic extractor would fetch arbitrary URLs; only known platforms are allowed.
        "--use-extractors", "all,-generic",
        "--max-filesize", str(max_bytes),
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
        "-P", str(scratch), "-o", "source.%(ext)s", "--", url,
    ]
    try:
        await run_process(argv, timeout=timeout, cwd=scratch, cancelled=cancelled)
    except ProcessCancelled:
        raise
    except Exception as exc:
        detail = (getattr(exc, "stderr", None) or str(exc)).strip().splitlines()
        raise IngestError(f"yt-dlp failed: {detail[-1][:200] if detail else type(exc).__name__}") from exc
    files = [p for p in scratch.iterdir() if p.is_file() and p.suffix not in (".part", ".ytdl")]
    if len(files) != 1:
        raise IngestError(f"yt-dlp produced {len(files)} files, expected exactly 1")
    return files[0]


async def fetch_source(
    url: str,
    dest: Path,
    *,
    cancelled: asyncio.Event,
    progress: Callable[[int, str], None],
    timeout: float = 3600.0,
    max_bytes: int = MAX_SOURCE_BYTES,
) -> Path:
    """Download ``url`` to ``dest`` (which must not exist yet) and verify it is media."""
    _check_disk(dest.parent)
    scratch = Path(tempfile.mkdtemp(prefix=f"{dest.name}.download.", suffix=".part", dir=dest.parent))
    try:
        if uses_ytdlp(url):
            await asyncio.to_thread(validate_ytdlp_url, url)
            progress(2, "Downloading source with yt-dlp")
            downloaded = await _download_ytdlp(url, scratch, cancelled, max_bytes, timeout)
        else:
            await asyncio.to_thread(validate_url, url)
            progress(2, "Downloading source")
            downloaded = scratch / "source.media"
            await asyncio.wait_for(_download_direct(url, downloaded, cancelled, max_bytes), timeout)
        try:
            await asyncio.to_thread(probe_media, downloaded)
        except ValueError as exc:
            raise IngestError(f"downloaded file is not media: {exc}", retryable=False) from exc
        await asyncio.to_thread(atomic_promote, downloaded, dest)
        return dest
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
