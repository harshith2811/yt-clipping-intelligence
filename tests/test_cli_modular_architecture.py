"""
Architectural Verification Tests: CLI, Router, Pluggable Compute, and JobPlan Dry-Run.
"""

import json
import argparse
import pytest
from unittest.mock import MagicMock, patch

from src.yt_clipping.cli.master_cli import build_parser, cmd_clip, cmd_run
from src.yt_clipping.orchestration.job_plan import (
    JobPlan,
    SourceInfo,
    ContentIntelligence,
    VisualInstructions,
    PresentationInstructions,
    OutputConfiguration,
)
from src.yt_clipping.orchestration.compute import (
    LocalComputeProvider,
    RemoteComputeProvider,
    resolve_provider_name,
    get_compute_provider,
)
from src.yt_clipping.contracts.models import ClipJob, JobStage, JobStatus


def create_dummy_job_plan(video_id: str = "dQw4w9WgXcQ") -> JobPlan:
    return JobPlan(
        plan_id=f"plan-{video_id}-001",
        video_id=video_id,
        schema_version="1.0.0",
        source=SourceInfo(
            video_id=video_id,
            source_path="data/assets/test_vid.mp4",
            source_duration=120.0,
            clip_start=10.0,
            clip_end=40.0,
            clip_duration=30.0,
            source_metadata={"title": "Test Title"},
        ),
        intelligence=ContentIntelligence(
            candidate_id=f"cand-{video_id}",
            score=92.0,
            rationale="Exceptional retention and narrative hook",
            confidence_breakdown={"hook_score": 9.2, "moment_score": 8.5},
            dead_air_intervals=((15.0, 16.0),),
        ),
        visual=VisualInstructions(
            layout_mode="blur_background",
            aspect_ratio="9:16",
            target_width=1080,
            target_height=1920,
            crop_window={"x": 420, "y": 0, "w": 1080, "h": 1920},
            face_tracking_params={"smoothing": 0.85},
        ),
        presentation=PresentationInstructions(
            subtitle_preset="hormozi",
            font_family="Montserrat-ExtraBold",
            font_size=42,
            primary_color="&H00FFFFFF",
            highlight_color="&H0000FFFF",
            words=(dict(word="Test", start=10.0, end=10.5),),
        ),
        output=OutputConfiguration(
            vcodec="libx264",
            acodec="aac",
            fps=30,
            bitrate_kbps=4500,
        ),
    )


def test_router_priority_cli_over_env(monkeypatch):
    """Verify that CLI flag strictly overrides environment variable."""
    monkeypatch.setenv("COMPUTE_PROVIDER", "remote")
    # Explicit CLI argument overrides env
    assert resolve_provider_name("local") == "local"

    monkeypatch.setenv("COMPUTE_PROVIDER", "local")
    assert resolve_provider_name("remote") == "remote"


def test_router_env_fallback(monkeypatch):
    """Verify that environment variable is used when no CLI argument is given."""
    monkeypatch.setenv("COMPUTE_PROVIDER", "remote")
    assert resolve_provider_name(None) == "remote"

    monkeypatch.setenv("COMPUTE_PROVIDER", "local")
    assert resolve_provider_name(None) == "local"


def test_router_default_is_local(monkeypatch):
    """Verify zero-friction local execution is the absolute default."""
    monkeypatch.delenv("COMPUTE_PROVIDER", raising=False)
    assert resolve_provider_name(None) == "local"
    provider = get_compute_provider(None)
    assert isinstance(provider, LocalComputeProvider)
    assert provider.provider_name == "local"


def test_cli_parser_clip_subcommand():
    """Verify that parser cleanly parses 'clip' subcommand flags."""
    parser = build_parser()
    args = parser.parse_args([
        "clip",
        "--video-id", "dQw4w9WgXcQ",
        "--compute", "remote",
        "--dry-run",
        "--layout", "crop_center",
        "--enable-deadair-pruning",
    ])
    assert args.command == "clip"
    assert args.video_id == "dQw4w9WgXcQ"
    assert args.compute == "remote"
    assert args.dry_run is True
    assert args.layout == "crop_center"
    assert args.enable_deadair_pruning is True


def test_cli_cmd_clip_dry_run_outputs_valid_json_plan(capsys, monkeypatch):
    """
    Verify Task 4 & Step 3:
    Executing clip with --dry-run produces a valid, readable JSON JobPlan,
    skips rendering, and populates required sections.
    """
    video_id = "dQw4w9WgXcQ"
    plan = create_dummy_job_plan(video_id)

    fake_job = MagicMock(spec=ClipJob)
    fake_job.job_id = "job-dryrun-123"
    fake_job.job_plan = plan
    fake_job.rendered_clip = None

    class MockPipeline:
        def __init__(self, **kwargs):
            self.compute_provider = LocalComputeProvider()

        def process_video(self, **kwargs):
            # Assert plan_only is True during dry-run
            assert kwargs.get("plan_only") is True
            return fake_job

    monkeypatch.setattr("src.yt_clipping.cli.master_cli.build_pipeline", lambda **k: MockPipeline(**k))

    parser = build_parser()
    args = parser.parse_args(["clip", "--video-id", video_id, "--dry-run"])
    cmd_clip(args)

    captured = capsys.readouterr()
    assert "[*] Execution Mode: DRY-RUN (JobPlan Generation & Inspection Only)" in captured.out
    assert "IMMUTABLE JOB PLAN" in captured.out
    assert f"[SUCCESS] JobPlan Generated: plan-{video_id}-001" in captured.out
    assert "Dry-run complete. Compute provider was NOT invoked." in captured.out

    # Verify JSON output is present and valid
    raw_json = captured.out[captured.out.index("{"):captured.out.rindex("}") + 1]
    deserialized = json.loads(raw_json)
    assert deserialized["plan_id"] == f"plan-{video_id}-001"
    assert deserialized["source"]["video_id"] == video_id
    assert deserialized["intelligence"]["score"] == 92.0
    assert deserialized["visual"]["layout_mode"] == "blur_background"
    assert deserialized["presentation"]["subtitle_preset"] == "hormozi"
    assert deserialized["visual"]["target_width"] == 1080
    assert deserialized["visual"]["target_height"] == 1920
    assert deserialized["output"]["vcodec"] == "libx264"


def test_cli_cmd_clip_respects_compute_provider(monkeypatch, capsys):
    """Verify that cmd_clip forwards compute provider choice."""
    captured_kwargs = {}
    video_id = "rsOiZE19RVo"

    class MockPipeline:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)
            self.compute_provider = RemoteComputeProvider(endpoint_url="http://remote.worker")

        def process_video(self, **kwargs):
            fake_job = MagicMock(spec=ClipJob)
            fake_job.job_id = "job-exec-456"
            fake_job.job_plan = create_dummy_job_plan(video_id)
            fake_job.rendered_clip = MagicMock()
            fake_job.rendered_clip.file_path = "data/rendered_clips/clip.mp4"
            fake_job.rendered_clip.file_hash = "abc123hash"
            fake_job.qa_report = MagicMock()
            fake_job.qa_report.status = "PASSED"
            return fake_job

    monkeypatch.setattr("src.yt_clipping.cli.master_cli.build_pipeline", lambda **k: MockPipeline(**k))

    parser = build_parser()
    args = parser.parse_args(["clip", "--video-id", video_id, "--compute", "remote"])
    cmd_clip(args)

    captured = capsys.readouterr()
    assert captured_kwargs.get("compute_provider") == "remote"
    assert "[*] Compute Target: remote" in captured.out
    assert "[SUCCESS] Clip Rendered via remote compute!" in captured.out


def test_cli_cmd_run_backward_compatibility(monkeypatch, capsys):
    """Verify that existing 'run' command continues working exactly as before."""
    captured_kwargs = {}
    video_id = "jNQXAC9IVRw"

    class MockPipeline:
        def __init__(self, **kwargs):
            pass

        def process_video(self, **kwargs):
            captured_kwargs.update(kwargs)
            fake_job = MagicMock(spec=ClipJob)
            fake_job.job_id = "job-run-789"
            fake_job.current_stage = JobStage.HANDED_OFF
            fake_job.status = JobStatus.SUCCEEDED
            fake_job.candidate = None
            fake_job.rendered_clip = None
            fake_job.qa_report = None
            fake_job.handoff_receipt = None
            return fake_job

    monkeypatch.setattr("src.yt_clipping.cli.master_cli.build_pipeline", lambda **k: MockPipeline(**k))

    parser = build_parser()
    args = parser.parse_args(["run", "--video-id", video_id])
    cmd_run(args)

    assert captured_kwargs.get("video_id") == video_id
    assert captured_kwargs.get("dry_run") is True  # Default legacy behavior
    assert captured_kwargs.get("dry_run") is True  # Default legacy behavior
