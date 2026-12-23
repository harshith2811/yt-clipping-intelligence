"""YouTube Shorts resumable uploader (Data API v3) with reconciliation instead of blind retries."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from .common import (  # noqa: F401 - re-exported for callers and tests
    ApprovalHashMismatchError,
    NotSentError,
    OutcomeUnknownError,
    PublishAttempt,
    check_response,
    compute_file_sha256,
    verify_approval,
)
from .quota import check_and_reserve_quota

logger = logging.getLogger("ytc.publishing.youtube")

UPLOAD_INIT_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK_SIZE = 1024 * 1024  # must stay a multiple of 256 KiB
MAX_STALLS = 5


@dataclass(frozen=True)
class UploadStatus:
    """Authoritative answer from the resumable session."""

    complete: bool
    offset: int = 0
    video_id: Optional[str] = None


def _offset(resp: httpx.Response) -> int:
    """Bytes stored, from a 308. No Range header means the server has stored nothing."""
    match = re.fullmatch(r"bytes=0-(\d+)", resp.headers.get("Range", ""))
    return int(match.group(1)) + 1 if match else 0


async def query_upload_status(upload_url: str, file_size: int, client: httpx.AsyncClient) -> UploadStatus:
    """Ask the session what really happened. Raises OutcomeUnknownError when it cannot say."""
    try:
        resp = await client.put(upload_url, headers={"Content-Range": f"bytes */{file_size}", "Content-Length": "0"})
    except httpx.HTTPError as exc:
        raise OutcomeUnknownError(f"status query failed: {type(exc).__name__}", upload_url) from exc
    if resp.status_code in (200, 201):
        return UploadStatus(True, file_size, _video_id(resp))
    if resp.status_code == 308:
        return UploadStatus(False, _offset(resp))
    raise OutcomeUnknownError(f"upload session answered HTTP {resp.status_code}", upload_url)


async def query_resumable_offset(upload_url: str, file_size: int, client: httpx.AsyncClient) -> int:
    """Bytes the session holds; equals ``file_size`` when the upload is already complete."""
    return (await query_upload_status(upload_url, file_size, client)).offset


def _video_id(resp: httpx.Response) -> Optional[str]:
    try:
        return resp.json().get("id")
    except (ValueError, AttributeError):
        return None


async def upload_youtube_short(
    video_path: Path | str,
    access_token: str,
    title: str,
    description: str = "",
    tags: Optional[list[str]] = None,
    privacy_status: str = "private",
    approval_sha256: Optional[str] = None,
    db: Any = None,
    intent_id: str = "default_intent",
    clip_id: str = "clip_0",
    metadata_hash: str = "",
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Upload an approved artifact. Raises NotSentError (safe) or OutcomeUnknownError (never retry)."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {path.name}")
    sha = await asyncio.to_thread(verify_approval, path, approval_sha256)
    if privacy_status not in ("public", "unlisted", "private"):
        raise NotSentError("invalid privacy status", retryable=False)

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=60.0)
    try:
        with PublishAttempt(db, intent_id=intent_id, clip_id=clip_id, platform="youtube", artifact_sha256=sha,
                            metadata_hash=metadata_hash) as attempt:
            if db is not None:
                check_and_reserve_quota(db, platform="youtube", action="videos.insert")
            size = path.stat().st_size
            init = check_response(await http.post(
                UPLOAD_INIT_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "X-Upload-Content-Type": "video/mp4",
                    "X-Upload-Content-Length": str(size),
                },
                json={
                    "snippet": {"title": title[:100], "description": description[:5000],
                                "tags": tags or ["Shorts"], "categoryId": "22"},
                    "status": {"privacyStatus": privacy_status, "selfDeclaredMadeForKids": False},
                },
            ), "YouTube upload initialisation", ok=(200, 201))
            upload_url = init.headers.get("Location")
            if not upload_url:
                raise NotSentError("YouTube returned no upload session", retryable=True)

            attempt.sending(resumable_url=upload_url, file_size=size)
            video_id = await _send(http, upload_url, path, size, attempt)
            attempt.published(video_id)
        logger.info("YouTube video published: %s", video_id)
        return {"video_id": video_id, "platform": "youtube", "url": f"https://youtube.com/shorts/{video_id}",
                "title": title, "privacy": privacy_status}
    finally:
        if own_client:
            await http.aclose()


async def _send(http: httpx.AsyncClient, upload_url: str, path: Path, size: int, attempt: PublishAttempt) -> str:
    offset = stalls = 0
    with open(path, "rb") as fh:
        while True:
            fh.seek(offset)
            chunk = await asyncio.to_thread(fh.read, min(CHUNK_SIZE, size - offset))
            end = offset + len(chunk) - 1
            # Any transport error here propagates to PublishAttempt, which records RECONCILE_REQUIRED.
            resp = await http.put(upload_url, content=chunk, headers={
                "Content-Length": str(len(chunk)), "Content-Range": f"bytes {offset}-{end}/{size}"})

            if resp.status_code in (200, 201):
                video_id = _video_id(resp)
            elif resp.status_code >= 500 or resp.status_code == 429:
                await asyncio.sleep(min(2.0 ** stalls, 16.0))
                status = await query_upload_status(upload_url, size, http)  # ask, never assume
                if not status.complete:
                    stalls = stalls + 1 if status.offset <= offset else 0
                    offset = status.offset
                    if stalls > MAX_STALLS:
                        raise OutcomeUnknownError("upload stopped making progress", upload_url)
                    continue
                video_id = status.video_id
            elif resp.status_code == 308:
                stored = _offset(resp)
                stalls = stalls + 1 if stored <= offset else 0
                offset = stored
                if stalls > MAX_STALLS:
                    raise OutcomeUnknownError("upload stopped making progress", upload_url)
                if offset >= size:
                    raise OutcomeUnknownError("all bytes stored but no completion was reported", upload_url)
                continue
            elif resp.status_code in (404, 410):
                raise OutcomeUnknownError("the upload session no longer exists", upload_url)
            else:
                raise attempt.refused(f"YouTube rejected the upload: HTTP {resp.status_code}")
            if not video_id:
                raise OutcomeUnknownError("YouTube reported success without a video id", upload_url)
            return video_id


async def reconcile_youtube(detail: Dict[str, Any], client: httpx.AsyncClient) -> tuple[str, Optional[str]]:
    """Return ``("PUBLISHED", id)`` or ``("NOT_SENT", None)``; raise OutcomeUnknownError otherwise."""
    url, size = detail.get("resumable_url"), detail.get("file_size")
    if not url or not size:
        raise OutcomeUnknownError("no upload session was recorded")
    status = await query_upload_status(url, int(size), client)
    if status.complete:
        if not status.video_id:
            raise OutcomeUnknownError("upload is complete but its video id is unknown", url)
        return "PUBLISHED", status.video_id
    return "NOT_SENT", None  # an incomplete session never becomes a video
