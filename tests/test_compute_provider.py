"""
Unit tests for Pluggable ComputeProvider Architecture.
Verifies LocalComputeProvider, RemoteComputeProvider, Router precedence, and error boundaries.
"""

import os
import pytest
from unittest.mock import patch, MagicMock

from src.yt_clipping.orchestration.compute import (
    ComputeProvider,
    LocalComputeProvider,
    RemoteComputeProvider,
    get_compute_provider,
    resolve_provider_name,
    RenderResult,
    HealthStatus,
)
from src.yt_clipping.orchestration.job_plan import (
    JobPlan,
    SourceInfo,
    ContentIntelligence,
    VisualInstructions,
    PresentationInstructions,
    OutputConfiguration,
)
from src.yt_clipping.contracts.models import RenderedClip


@pytest.fixture
def dummy_job_plan():
    return JobPlan(
        plan_id="plan_test_compute",
        video_id="vid_test_123",
        source=SourceInfo(
            video_id="vid_test_123",
            source_path="data/assets/sample.mp4",
            source_duration=60.0,
            clip_start=5.0,
            clip_end=25.0,
            clip_duration=20.0,
        ),
        intelligence=ContentIntelligence(
            candidate_id="cand_compute_test",
            score=89.0,
            rationale="High energy viral moment",
        ),
        visual=VisualInstructions(layout_mode="blur_background"),
        presentation=PresentationInstructions(subtitle_preset="hormozi"),
        output=OutputConfiguration(
            output_dir="data/rendered_clips",
            output_filename="cand_compute_test.mp4",
            output_path="data/rendered_clips/cand_compute_test.mp4",
        ),
    )


def test_local_compute_provider_protocol():
    provider = LocalComputeProvider()
    assert isinstance(provider, ComputeProvider)
    capabilities = provider.get_capabilities()
    assert "ffmpeg" in capabilities
    assert "local_execution" in capabilities
    assert "job_plan_v1" in capabilities


def test_local_compute_provider_health():
    provider = LocalComputeProvider()
    health = provider.probe_health()
    assert isinstance(health, HealthStatus)
    assert health.provider == "local"
    assert health.status in ("HEALTHY", "DEGRADED", "UNHEALTHY")


def test_local_compute_provider_execute_mocked_renderer(dummy_job_plan):
    mock_renderer = MagicMock()
    mock_rendered_clip = RenderedClip(
        clip_id="cand_compute_test",
        job_id="job_compute_test",
        candidate_id="cand_compute_test",
        file_path="data/rendered_clips/cand_compute_test.mp4",
        file_hash="sha256_mock_hash",
        duration_seconds=20.0,
        width=1080,
        height=1920,
        manifest_path="data/rendered_clips/cand_compute_test.json",
        rendered_at="2026-11-24T00:00:00Z",
    )
    mock_renderer.render_clip.return_value = mock_rendered_clip

    provider = LocalComputeProvider(renderer=mock_renderer)
    result = provider.execute_render(dummy_job_plan)

    assert isinstance(result, RenderResult)
    assert result.success is True
    assert result.clip_id == "cand_compute_test"
    assert result.output_path == "data/rendered_clips/cand_compute_test.mp4"
    assert result.duration_seconds == 20.0
    assert result.file_hash == "sha256_mock_hash"
    assert result.provider_name == "local"

    # Verify legacy conversion
    clip = result.to_rendered_clip()
    assert clip.clip_id == "cand_compute_test"
    assert clip.file_path == "data/rendered_clips/cand_compute_test.mp4"


def test_remote_compute_provider_unconfigured(dummy_job_plan):
    with patch.dict(os.environ, {}, clear=True):
        provider = RemoteComputeProvider(endpoint_url=None)
        assert provider.is_configured() is False

        health = provider.probe_health()
        assert health.status == "UNCONFIGURED"
        assert health.available is False

        result = provider.execute_render(dummy_job_plan)
        assert result.success is False
        assert "not configured" in result.error_message


def test_remote_compute_provider_mock_http(dummy_job_plan):
    provider = RemoteComputeProvider(endpoint_url="http://mock-worker:8080", api_key="secret123")
    assert provider.is_configured() is True

    mock_resp = MagicMock()
    mock_resp.getcode.return_value = 200
    mock_resp.read.return_value = (
        b'{"success": true, "output_path": "remote/out.mp4", "clip_id": "cand_compute_test", '
        b'"duration_seconds": 20.0, "file_hash": "rem_hash", "file_size_bytes": 5000}'
    )

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value.__enter__.return_value = mock_resp
        result = provider.execute_render(dummy_job_plan)
        assert result.success is True
        assert result.clip_id == "cand_compute_test"
        assert result.output_path == "remote/out.mp4"
        assert result.provider_name == "remote"


def test_compute_router_precedence():
    # 1. Default when nothing is passed or set
    with patch.dict(os.environ, {}, clear=True):
        assert resolve_provider_name(None) == "local"
        provider = get_compute_provider(None)
        assert isinstance(provider, LocalComputeProvider)

    # 2. Environment variable when explicit is None
    with patch.dict(os.environ, {"COMPUTE_PROVIDER": "remote"}):
        assert resolve_provider_name(None) == "remote"
        provider = get_compute_provider(None)
        assert isinstance(provider, RemoteComputeProvider)

    # 3. Explicit CLI option overrides environment variable
    with patch.dict(os.environ, {"COMPUTE_PROVIDER": "remote"}):
        assert resolve_provider_name("local") == "local"
        provider = get_compute_provider("local")
        assert isinstance(provider, LocalComputeProvider)

    # 4. Explicit remote
    with patch.dict(os.environ, {"COMPUTE_PROVIDER": "local"}):
        assert resolve_provider_name("remote") == "remote"
        provider = get_compute_provider("remote")
        assert isinstance(provider, RemoteComputeProvider)

    # 5. Invalid provider raises ValueError
    with pytest.raises(ValueError, match="Unsupported compute provider"):
        resolve_provider_name("quantum")
