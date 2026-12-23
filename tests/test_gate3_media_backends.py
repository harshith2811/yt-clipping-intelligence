"""Gate 3: Media and Processing Backends Verification Test Suite.

Tests real video probing, YuNet face tracking, 9:16 smart reframing,
karaoke ASS subtitle generation, hardware/software H.264 rendering,
and 720p micro-proxy generation.
"""

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from ytc_edge.db import EdgeDatabase
from ytc_edge.executor import JobExecutor
from ytc_edge.router import BackendRouter
from ytc_protocol.job_spec import JobSpec, SourceSpec, StepSpec


@pytest.fixture
def sample_video(tmp_path: Path) -> Path:
    """Generate a real 3-second 640x360 test video using FFmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        pytest.skip("ffmpeg not available on system PATH")

    vid_path = tmp_path / "sample_test_video.mp4"
    cmd = [
        ffmpeg_bin, "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc=duration=3:size=640x360:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=1000:duration=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-f", "mp4",
        str(vid_path),
    ]
    subprocess.run(cmd, check=True)
    return vid_path


def test_backends_discovery_and_probes():
    """Verify all media backends are properly registered and probed."""
    router = BackendRouter()
    probes = router.probe_all()

    assert "ffmpeg_system" in probes
    assert probes["ffmpeg_system"].available is True
    assert "media.probe" in probes["ffmpeg_system"].capabilities
    assert "media.proxy720" in probes["ffmpeg_system"].capabilities
    assert "render.h264.libx264" in probes["ffmpeg_system"].capabilities

    assert "vision" in probes
    assert probes["vision"].available is True
    assert "vision.face.yunet" in probes["vision"].capabilities
    assert "vision.reframe.9x16" in probes["vision"].capabilities

    assert "captions" in probes
    assert probes["captions"].available is True
    assert "captions.ass.karaoke" in probes["captions"].capabilities

    assert "layouts" in probes
    assert probes["layouts"].available is True
    assert "layout.interview" in probes["layouts"].capabilities


@pytest.mark.asyncio
async def test_full_media_pipeline_execution(tmp_path: Path, sample_video: Path):
    """Executes probe -> face track -> smart reframe -> captions -> render -> proxy."""
    db = EdgeDatabase(tmp_path / "edge.db")
    router = BackendRouter()
    executor = JobExecutor(db, router, workdir_root=tmp_path / "work", media_root=sample_video.parent)

    job_id = f"job_gate3_{uuid.uuid4().hex[:8]}"
    fence = 1

    sample_segments = [
        {
            "id": 1,
            "start": 0.5,
            "end": 2.5,
            "text": "Welcome to hybrid video intelligence",
            "words": [
                {"word": "Welcome", "start": 0.5, "end": 0.9},
                {"word": "to", "start": 0.9, "end": 1.1},
                {"word": "hybrid", "start": 1.1, "end": 1.5},
                {"word": "video", "start": 1.5, "end": 1.9},
                {"word": "intelligence", "start": 1.9, "end": 2.5},
            ],
        }
    ]

    spec = JobSpec(
        source=SourceSpec(kind="local_ref", uri=sample_video.name),
        steps=[
            # Step 1: Probe video
            StepSpec(
                id="probe_step",
                capability="media.probe",
                inputs={"video_path": "@source"},
            ),
            # Step 2: Face tracking
            StepSpec(
                id="face_step",
                capability="vision.face.yunet",
                inputs={"video_path": "@source", "output_json": "faces.json"},
                depends_on=["probe_step"],
            ),
            # Step 3: Smart Reframe to 9:16
            StepSpec(
                id="reframe_step",
                capability="vision.reframe.9x16",
                inputs={
                    "faces_json": "{workdir}/faces.json",
                    "width": "$steps.probe_step.outputs.width",
                    "height": "$steps.probe_step.outputs.height",
                    "output_json": "reframe.json",
                },
                depends_on=["face_step"],
            ),
            # Step 4: Karaoke captions
            StepSpec(
                id="captions_step",
                capability="captions.ass.karaoke",
                inputs={
                    "segments": sample_segments,
                    "video_width": 1080,
                    "video_height": 1920,
                    "output_ass": "karaoke.ass",
                },
                depends_on=["probe_step"],
            ),
            # Step 5: Render final 9:16 clip
            StepSpec(
                id="render_step",
                capability="render.h264.libx264",
                inputs={
                    "video_path": "@source",
                    "crop_filter": "$steps.reframe_step.outputs.crop_filter",
                    "ass_path": "{workdir}/karaoke.ass",
                    "output_name": f"{job_id}_c1.mp4",
                    "duration_s": 2.5,
                },
                depends_on=["reframe_step", "captions_step"],
            ),
            # Step 6: Micro-proxy 720p + poster
            StepSpec(
                id="proxy_step",
                capability="media.proxy720",
                inputs={
                    "video_path": f"{{workdir}}/{job_id}_c1.mp4",
                    "output_proxy": f"{job_id}_proxy.mp4",
                    "output_poster": f"{job_id}_poster.webp",
                },
                depends_on=["render_step"],
            ),
        ],
    )

    artifacts = await executor.execute_job(job_id, fence, spec)
    assert len(artifacts) >= 1

    final_clip = next(a for a in artifacts if a.clip_id == f"{job_id}_c1")
    assert final_clip.byte_size > 0
    assert len(final_clip.sha256) == 64

    # Verify workdir artifacts on disk
    workdir = tmp_path / "work" / job_id
    assert (workdir / "faces.json").is_file()
    assert (workdir / "reframe.json").is_file()
    assert (workdir / "karaoke.ass").is_file()
    assert (workdir / f"{job_id}_c1.mp4").is_file()
    assert (workdir / f"{job_id}_proxy.mp4").is_file()

    # Check ASS file content for karaoke tags
    ass_content = (workdir / "karaoke.ass").read_text(encoding="utf-8")
    assert "[Script Info]" in ass_content
    assert "{\\k" in ass_content
    assert "intelligence" in ass_content
