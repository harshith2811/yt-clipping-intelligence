"""Facebook Page Reels publishing via the Meta Graph API."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from .common import NotSentError, OutcomeUnknownError, PublishAttempt, check_response, verify_approval
from .quota import check_and_reserve_quota

logger = logging.getLogger("ytc.publishing.facebook")

GRAPH_API_BASE = "https://graph.facebook.com/v19.0"


async def upload_facebook_reel(
    video_path: Path | str,
    access_token: str,
    page_id: str,
    title: str = "",
    description: str = "",
    approval_sha256: Optional[str] = None,
    db: Any = None,
    intent_id: str = "fb_intent",
    clip_id: str = "clip_0",
    metadata_hash: str = "",
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Publish an approved artifact to a Page's Reels."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {path.name}")
    if not page_id or not all(c.isalnum() or c == "_" for c in page_id):
        raise NotSentError("invalid Facebook page id", retryable=False)
    sha = await asyncio.to_thread(verify_approval, path, approval_sha256)

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=120.0)
    auth = {"Authorization": f"Bearer {access_token}"}
    reels = f"{GRAPH_API_BASE}/{page_id}/video_reels"
    try:
        with PublishAttempt(db, intent_id=intent_id, clip_id=clip_id, platform="facebook", artifact_sha256=sha,
                            metadata_hash=metadata_hash) as attempt:
            if db is not None:
                check_and_reserve_quota(db, platform="facebook", action="video_reels")
            started = check_response(await http.post(reels, headers=auth, json={"upload_phase": "start"}),
                                     "Facebook upload start").json()
            video_id, upload_url = started.get("video_id"), started.get("upload_url")
            if not video_id or not upload_url:
                raise NotSentError("Facebook returned no upload session", retryable=True)

            attempt.sending(video_id=str(video_id))
            content = await asyncio.to_thread(path.read_bytes)
            upload = await http.post(upload_url, content=content, headers={
                "Authorization": f"OAuth {access_token}", "offset": "0", "file_size": str(len(content))})
            if upload.status_code >= 500:
                raise OutcomeUnknownError(f"binary upload answered HTTP {upload.status_code}")
            if upload.status_code not in (200, 204):
                raise attempt.refused(f"Facebook rejected the video: HTTP {upload.status_code}")

            finished = await http.post(reels, headers=auth, json={
                "upload_phase": "finish", "video_id": video_id, "video_state": "PUBLISHED",
                "title": title[:100], "description": description[:2000]})
            if finished.status_code >= 500 or finished.status_code == 429:
                raise OutcomeUnknownError(f"finish phase answered HTTP {finished.status_code}")
            if finished.status_code != 200:
                raise attempt.refused(f"Facebook refused to publish: HTTP {finished.status_code}")
            attempt.published(str(video_id))
        return {"video_id": video_id, "platform": "facebook", "url": f"https://www.facebook.com/reel/{video_id}"}
    finally:
        if own_client:
            await http.aclose()


async def reconcile_facebook(detail: Dict[str, Any], access_token: str,
                             client: httpx.AsyncClient) -> tuple[str, Optional[str]]:
    video_id = detail.get("video_id")
    if not video_id:
        raise OutcomeUnknownError("no video id was recorded")
    try:
        resp = await client.get(f"{GRAPH_API_BASE}/{video_id}", params={"fields": "status"},
                                headers={"Authorization": f"Bearer {access_token}"})
        status = resp.json().get("status", {}) if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise OutcomeUnknownError(f"status query failed: {type(exc).__name__}") from exc
    phase = (status.get("publishing_phase") or {}).get("status")
    if phase == "complete":
        return "PUBLISHED", str(video_id)
    if status.get("video_status") in ("error", "expired"):
        return "NOT_SENT", None
    raise OutcomeUnknownError(f"publishing phase is {phase}")
