"""Instagram Reels publishing via the Meta Graph API."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from .common import NotSentError, OutcomeUnknownError, PublishAttempt, check_response, verify_approval
from .quota import check_and_reserve_quota

logger = logging.getLogger("ytc.publishing.instagram")

GRAPH_API_BASE = "https://graph.facebook.com/v19.0"
POLL_INTERVAL_S = 2.0
POLL_ATTEMPTS = 150


async def upload_instagram_reel(
    video_path: Path | str,
    access_token: str,
    ig_user_id: str,
    caption: str = "",
    approval_sha256: Optional[str] = None,
    db: Any = None,
    intent_id: str = "ig_intent",
    clip_id: str = "clip_0",
    metadata_hash: str = "",
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Publish an approved artifact as a Reel."""
    path = Path(video_path)
    if not path.is_file():
        raise FileNotFoundError(f"Video file not found: {path.name}")
    if not ig_user_id.isdigit():
        raise NotSentError("Instagram user id must be numeric", retryable=False)
    sha = await asyncio.to_thread(verify_approval, path, approval_sha256)

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=120.0)
    # The token travels only in a header: query strings end up in access logs.
    auth = {"Authorization": f"Bearer {access_token}"}
    try:
        with PublishAttempt(db, intent_id=intent_id, clip_id=clip_id, platform="instagram", artifact_sha256=sha,
                            metadata_hash=metadata_hash) as attempt:
            if db is not None:
                check_and_reserve_quota(db, platform="instagram", action="media.publish")
            created = check_response(await http.post(
                f"{GRAPH_API_BASE}/{ig_user_id}/media", headers=auth,
                json={"media_type": "REELS", "caption": caption[:2200], "upload_type": "resumable"},
            ), "Instagram container creation").json()
            container, upload_uri = created.get("id"), created.get("uri")
            if not container or not upload_uri:
                raise NotSentError("Instagram returned no upload container", retryable=True)

            attempt.sending(container_id=str(container))
            content = await asyncio.to_thread(path.read_bytes)
            upload = await http.post(upload_uri, content=content, headers={
                "Authorization": f"OAuth {access_token}", "offset": "0", "file_size": str(len(content))})
            if upload.status_code >= 500:
                raise OutcomeUnknownError(f"binary upload answered HTTP {upload.status_code}")
            if upload.status_code not in (200, 204):
                raise attempt.refused(f"Instagram rejected the video: HTTP {upload.status_code}")

            for _ in range(POLL_ATTEMPTS):
                await asyncio.sleep(POLL_INTERVAL_S)
                poll = await http.get(f"{GRAPH_API_BASE}/{container}", headers=auth, params={"fields": "status_code"})
                code = poll.json().get("status_code") if poll.status_code == 200 else None
                if code == "FINISHED":
                    break
                if code in ("ERROR", "EXPIRED"):
                    raise attempt.refused(f"Instagram processing ended with {code}")
            else:
                # media_publish was never called, so nothing can be live.
                raise attempt.refused("Instagram did not finish processing the video in time")

            published = await http.post(f"{GRAPH_API_BASE}/{ig_user_id}/media_publish", headers=auth,
                                        json={"creation_id": container})
            if published.status_code >= 500 or published.status_code == 429:
                raise OutcomeUnknownError(f"media_publish answered HTTP {published.status_code}")
            if published.status_code != 200:
                raise attempt.refused(f"Instagram refused to publish: HTTP {published.status_code}")
            media_id = published.json().get("id")
            if not media_id:
                raise OutcomeUnknownError("media_publish succeeded without a media id")
            attempt.published(str(media_id))
        return {"media_id": media_id, "platform": "instagram", "container_id": container}
    finally:
        if own_client:
            await http.aclose()


async def reconcile_instagram(detail: Dict[str, Any], access_token: str,
                              client: httpx.AsyncClient) -> tuple[str, Optional[str]]:
    container = detail.get("container_id")
    if not container:
        raise OutcomeUnknownError("no container was recorded")
    try:
        resp = await client.get(f"{GRAPH_API_BASE}/{container}", params={"fields": "status_code"},
                                headers={"Authorization": f"Bearer {access_token}"})
        code = resp.json().get("status_code") if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        raise OutcomeUnknownError(f"status query failed: {type(exc).__name__}") from exc
    if code == "PUBLISHED":
        return "PUBLISHED", None
    if code in ("ERROR", "EXPIRED"):
        return "NOT_SENT", None  # such a container can never be published
    # FINISHED / IN_PROGRESS: a delayed media_publish could still land, so this stays unresolved.
    raise OutcomeUnknownError(f"container status is {code}")
