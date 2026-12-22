"""Gate 4: Residential Social Publishing and Quota Ledger Verification Test Suite.

Verifies:
- SHA-256 approval hash integrity checks (tamper detection)
- Quota ledger accounting and daily limit trip (8000 points limit)
- YouTube resumable 1 MiB chunked upload protocol
- Zero blind retries: network timeout flags RECONCILE_REQUIRED
- Instagram & Facebook publishing flows
"""

import json
from pathlib import Path

import httpx
import pytest

from ytc_backends.publishing.facebook import upload_facebook_reel
from ytc_backends.publishing.instagram import upload_instagram_reel
from ytc_backends.publishing.quota import (
    QuotaExceededError,
    check_and_reserve_quota,
)
from ytc_backends.publishing.youtube import (
    ApprovalHashMismatchError,
    OutcomeUnknownError,
    compute_file_sha256,
    upload_youtube_short,
)
from ytc_edge.db import EdgeDatabase


@pytest.fixture
def dummy_video(tmp_path: Path) -> Path:
    p = tmp_path / "dummy_short_clip.mp4"
    # Write 2.5 MiB of data so it spans 3 chunks (1 MiB, 1 MiB, 0.5 MiB)
    data = b"0" * (1024 * 1024 * 2 + 512 * 1024)
    p.write_bytes(data)
    return p


def test_quota_ledger_accounting_and_threshold(tmp_path: Path):
    """Test quota recording and enforcement at 8000 point threshold."""
    db = EdgeDatabase(tmp_path / "edge.db")

    # Initial usage is 0
    assert db.get_daily_quota_points("youtube") == 0

    # 4 uploads at 1600 = 6400 points
    for _ in range(4):
        check_and_reserve_quota(db, platform="youtube", action="videos.insert", points=1600)

    assert db.get_daily_quota_points("youtube") == 6400

    # 5th upload: 6400 + 1600 = 8000 points (allowed at threshold)
    check_and_reserve_quota(db, platform="youtube", action="videos.insert", points=1600)
    assert db.get_daily_quota_points("youtube") == 8000

    # 6th upload: 8000 + 1600 = 9600 > 8000 -> must raise QuotaExceededError
    with pytest.raises(QuotaExceededError, match="would exceed safe threshold"):
        check_and_reserve_quota(db, platform="youtube", action="videos.insert", points=1600)


@pytest.mark.asyncio
async def test_approval_hash_mismatch_prevents_publish(dummy_video: Path, tmp_path: Path):
    """Publishing must fail-closed if artifact SHA-256 differs from approval hash."""
    db = EdgeDatabase(tmp_path / "edge.db")
    fake_approved_sha = "0000000000000000000000000000000000000000000000000000000000000000"

    with pytest.raises(ApprovalHashMismatchError, match="APPROVAL_HASH_MISMATCH"):
        await upload_youtube_short(
            video_path=dummy_video,
            access_token="fake_token",
            title="Tampered Short",
            approval_sha256=fake_approved_sha,
            db=db,
        )

    # Intent must not have progressed
    assert db.get_daily_quota_points("youtube") == 0


@pytest.mark.asyncio
async def test_youtube_resumable_chunked_upload_success(dummy_video: Path, tmp_path: Path):
    """Verifies 1 MiB chunked upload protocol across 3 chunks."""
    db = EdgeDatabase(tmp_path / "edge.db")
    real_sha = compute_file_sha256(dummy_video)
    file_size = dummy_video.stat().st_size

    chunk_requests = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "uploadType=resumable" in url_str:
            # Session Init
            return httpx.Response(200, headers={"Location": "https://upload.example.com/session_123"})
        elif "session_123" in url_str:
            chunk_requests.append(request)
            crange = request.headers.get("Content-Range", "")
            # If final chunk
            if f"/{file_size}" in crange and crange.startswith("bytes 2097152-"):
                return httpx.Response(200, json={"id": "yt_video_abc123"})
            else:
                # Incomplete chunk
                end_byte = crange.split("-")[1].split("/")[0]
                return httpx.Response(308, headers={"Range": f"bytes=0-{end_byte}"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))

    result = await upload_youtube_short(
        video_path=dummy_video,
        access_token="test_token",
        title="Valid Short",
        approval_sha256=real_sha,
        db=db,
        intent_id="intent_test_1",
        clip_id="clip_test_1",
        client=client,
    )

    assert result["video_id"] == "yt_video_abc123"
    assert result["platform"] == "youtube"
    assert len(chunk_requests) == 3  # 3 chunks

    intent = db.get_publish_intent("intent_test_1")
    assert intent is not None
    assert intent["state"] == "PUBLISHED"
    assert db.get_daily_quota_points("youtube") == 1600


@pytest.mark.asyncio
async def test_youtube_network_drop_transitions_to_reconcile_required(dummy_video: Path, tmp_path: Path):
    """Network failure mid-upload must transition state to RECONCILE_REQUIRED without blind retries."""
    db = EdgeDatabase(tmp_path / "edge.db")
    real_sha = compute_file_sha256(dummy_video)

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "uploadType=resumable" in url_str:
            return httpx.Response(200, headers={"Location": "https://upload.example.com/session_drop"})
        elif "session_drop" in url_str:
            # Drop connection on chunk 1
            raise httpx.ConnectTimeout("Network dropped mid-chunk")
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))

    with pytest.raises(OutcomeUnknownError) as exc_info:
        await upload_youtube_short(
            video_path=dummy_video,
            access_token="test_token",
            title="Drop Test",
            approval_sha256=real_sha,
            db=db,
            intent_id="intent_drop_1",
            clip_id="clip_drop_1",
            client=client,
        )

    assert exc_info.value.outcome_unknown is True
    assert exc_info.value.resumable_url == "https://upload.example.com/session_drop"

    # Invariant: intent state in SQLite is RECONCILE_REQUIRED
    intent = db.get_publish_intent("intent_drop_1")
    assert intent is not None
    assert intent["state"] == "RECONCILE_REQUIRED"


@pytest.mark.asyncio
async def test_instagram_and_facebook_publish_flows(dummy_video: Path, tmp_path: Path):
    """Verify Instagram and Facebook Reels publishing APIs with mocked Graph API."""
    real_sha = compute_file_sha256(dummy_video)

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/media_publish" in url:
            return httpx.Response(200, json={"id": "ig_pub_999"})
        elif "/media" in url and "creation_id" not in url:
            return httpx.Response(200, json={"id": "container_123", "uri": "https://upload.example.com/ig_bin"})
        elif "/container_123" in url:
            return httpx.Response(200, json={"status_code": "FINISHED"})
        elif "ig_bin" in url:
            return httpx.Response(200)
        elif "/video_reels" in url:
            content = json.loads(request.content.decode("utf-8")) if request.content else {}
            if content.get("upload_phase") == "start":
                return httpx.Response(200, json={"video_id": "fb_reel_888", "upload_url": "https://upload.example.com/fb_bin"})
            elif content.get("upload_phase") == "finish":
                return httpx.Response(200, json={"success": True})
        elif "fb_bin" in url:
            return httpx.Response(200)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))

    # Instagram
    ig_res = await upload_instagram_reel(
        video_path=dummy_video,
        access_token="ig_token",
        ig_user_id="17841400",
        caption="IG Reel Test",
        approval_sha256=real_sha,
        client=client,
    )
    assert ig_res["media_id"] == "ig_pub_999"
    assert ig_res["platform"] == "instagram"

    # Facebook
    fb_res = await upload_facebook_reel(
        video_path=dummy_video,
        access_token="fb_token",
        page_id="10001234",
        title="FB Reel Test",
        approval_sha256=real_sha,
        client=client,
    )
    assert fb_res["video_id"] == "fb_reel_888"
    assert fb_res["platform"] == "facebook"
