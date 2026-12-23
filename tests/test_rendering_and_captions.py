"""
Tests for FFmpeg rendering filtergraphs, layout modes, subtitle generation, and atomic file promotion.
"""

import pytest
import os
from src.yt_clipping.contracts.models import HighlightCandidate, ScoreBreakdown, RenderProfile, Transcript, TranscriptSegment, WordTimestamp
from src.yt_clipping.rendering.captions import SubtitleGenerator
from src.yt_clipping.rendering.renderer import FFmpegRenderer


def test_repeated_exports_have_isolated_safe_paths(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    renderer = FFmpegRenderer(allow_synthetic=True)
    monkeypatch.setattr("src.yt_clipping.rendering.renderer.subprocess.run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr="test"))
    monkeypatch.setattr(renderer, "_generate_synthetic_test_clip",
                        lambda path, *args: Path(path).write_bytes(b"fixture"))
    candidate = HighlightCandidate(candidate_id="../candidate", video_id="../../source",
        start_seconds=0, end_seconds=10, duration_seconds=10,
        score=80, breakdown=ScoreBreakdown(), hook_title="Test")
    output = tmp_path / "exports"
    profile = RenderProfile(name="../../profile", layout_mode="crop_center", burn_subtitles=False)
    first = renderer.render_clip("source.mp4", candidate, profile, str(output))
    second = renderer.render_clip("source.mp4", candidate, profile, str(output))
    assert first.file_path != second.file_path
    for result in (first, second):
        assert Path(result.file_path).parent == output
        assert Path(result.manifest_path).parent == output
        assert Path(result.file_path).read_bytes() == b"fixture"


def test_ass_subtitle_generation_with_safe_margins(tmp_path):
    sub_gen = SubtitleGenerator()
    cand = HighlightCandidate(
        candidate_id="c1",
        video_id="v1",
        start_seconds=10.0,
        end_seconds=30.0,
        duration_seconds=20.0,
        score=75.0,
        breakdown=ScoreBreakdown(),
        hook_title="Subtitle Test",
    )
    words = [
        WordTimestamp(word="Building", start=10.0, end=10.5),
        WordTimestamp(word="reliable", start=10.6, end=11.2),
        WordTimestamp(word="AI", start=11.3, end=11.8),
        WordTimestamp(word="clipping", start=12.0, end=12.6),
    ]
    seg = TranscriptSegment(segment_id=1, start=10.0, end=15.0, text="Building reliable AI clipping", words=words)
    transcript = Transcript(
        video_id="v1", language="en", duration_seconds=60.0, text="Building reliable AI clipping", segments=[seg]
    )

    out_ass = str(tmp_path / "test_captions.ass")
    sub_gen.generate_ass(cand, transcript, out_ass)

    assert os.path.exists(out_ass)
    with open(out_ass, "r", encoding="utf-8") as f:
        content = f.read()

    # Verify 1080x1920 play resolution and safe vertical margins
    assert "PlayResX: 1080" in content
    assert "PlayResY: 1920" in content
    assert "MarginV" in content
    assert "Dialogue:" in content
    assert "Building reliable AI clipping" in content


def test_kinetic_karaoke_subtitle_generation(tmp_path):
    sub_gen = SubtitleGenerator(style_preset="karaoke")
    cand = HighlightCandidate(
        candidate_id="c_karaoke",
        video_id="v_karaoke",
        start_seconds=0.0,
        end_seconds=10.0,
        duration_seconds=10.0,
        score=85.0,
        breakdown=ScoreBreakdown(),
        hook_title="Karaoke Test",
    )
    words = [
        WordTimestamp(word="Automated", start=0.5, end=1.2),
        WordTimestamp(word="video", start=1.3, end=1.8),
        WordTimestamp(word="clipping", start=1.9, end=2.5),
    ]
    seg = TranscriptSegment(segment_id=1, start=0.5, end=2.5, text="Automated video clipping", words=words)
    transcript = Transcript(
        video_id="v_karaoke", language="en", duration_seconds=10.0, text="Automated video clipping", segments=[seg]
    )

    out_ass = str(tmp_path / "karaoke_captions.ass")
    sub_gen.generate_ass(cand, transcript, out_ass)

    assert os.path.exists(out_ass)
    with open(out_ass, "r", encoding="utf-8") as f:
        content = f.read()

    # Verify karaoke {\k...} tags and font styling
    assert r"{\k" in content
    assert "Style: Default,Anton,58" in content  # shipped OFL stand-in for Impact
    assert "MarginV,290" in content or "290,1" in content
    assert "Dialogue:" in content


def test_ffmpeg_filtergraph_construction():
    renderer = FFmpegRenderer()
    profile_center = RenderProfile(width=1080, height=1920, layout_mode="crop_center")
    vf_center = renderer.build_filtergraph(profile_center, subtitle_ass_path="subs.ass")
    assert "crop=ih*9/16:ih:(iw-ow)/2:0" in vf_center
    assert "scale=1080:1920" in vf_center
    assert "setsar=1" in vf_center
    assert "subtitles='subs.ass'" in vf_center

    cmd_center = renderer.build_ffmpeg_command("src.mp4", 0.0, 30.0, profile_center, "out.mp4", "subs.ass")
    assert "-vf" in cmd_center

    # Blur background padding layout
    profile_blur = RenderProfile(width=1080, height=1920, layout_mode="blur_background")
    vf_blur = renderer.build_filtergraph(profile_blur, subtitle_ass_path="subs.ass")
    assert "scale=135:240" in vf_blur and "boxblur=4:2" in vf_blur  # fast blur is the default
    full = renderer.build_filtergraph(RenderProfile(layout_mode="blur_background", fast_blur=False))
    assert "boxblur=25:5" in full
    assert "overlay=0:(H-h)/2" in vf_blur
    assert "setsar=1" in vf_blur
    assert "subtitles='subs.ass'" in vf_blur

    cmd_blur = renderer.build_ffmpeg_command("src.mp4", 0.0, 30.0, profile_blur, "out.mp4", "subs.ass")
    assert "-filter_complex" in cmd_blur
    assert "-map" in cmd_blur
    assert "[v]" in cmd_blur

    # Split screen dual-aspect 9:8 layout
    profile_split = RenderProfile(width=1080, height=1920, layout_mode="split_screen")
    vf_split = renderer.build_filtergraph(profile_split)
    assert "crop=ih*9/8:ih:0:0" in vf_split
    assert "crop=ih*9/8:ih:iw-ow:0" in vf_split
    assert "vstack=inputs=2[stacked]" in vf_split
    assert "[stacked]setsar=1[v]" in vf_split

    # Verify split screen with subtitles burns onto stacked pad
    vf_split_subs = renderer.build_filtergraph(profile_split, subtitle_ass_path="subs.ass")
    assert "[stacked]setsar=1,subtitles='subs.ass'" in vf_split_subs
    assert vf_split_subs.endswith("[v]")

    cmd_split = renderer.build_ffmpeg_command("src.mp4", 0.0, 30.0, profile_split, "out.mp4", "subs.ass")
    assert "-filter_complex" in cmd_split
    assert "-map" in cmd_split
    assert "[v]" in cmd_split

    # Verify NVIDIA NVENC GPU hardware encoder command assembly
    profile_nvenc = RenderProfile(vcodec="h264_nvenc")
    cmd_nvenc = renderer.build_ffmpeg_command("src.mp4", 0.0, 30.0, profile_nvenc, "out.mp4")
    assert "-c:v" in cmd_nvenc
    assert "h264_nvenc" in cmd_nvenc
    assert "-preset" in cmd_nvenc
    assert "p4" in cmd_nvenc
    assert "-cq" in cmd_nvenc


def test_atomic_file_promotion_and_synthetic_render(tmp_path):
    renderer = FFmpegRenderer()
    cand = HighlightCandidate(
        candidate_id="cand_test_atomic",
        video_id="vid_test_atomic",
        start_seconds=5.0,
        end_seconds=35.0,
        duration_seconds=30.0,
        score=82.0,
        breakdown=ScoreBreakdown(),
        hook_title="Atomic Render Test",
    )
    profile = RenderProfile()

    # Create dummy source
    src_file = str(tmp_path / "source.mp4")
    with open(src_file, "wb") as f:
        f.write(b"dummy source video payload")

    rendered = renderer.render_clip(
        source_path=src_file,
        candidate=cand,
        profile=profile,
        output_dir=str(tmp_path / "output"),
    )

    # Verify final artifact exists and temp file was cleaned up
    assert os.path.exists(rendered.file_path)
    assert not os.path.exists(f"{rendered.file_path}.tmp.mp4")
    assert os.path.exists(rendered.manifest_path)
    assert len(rendered.file_hash) == 64  # SHA-256


def test_hormozi_kinetic_bounce_subtitles_and_sentiment(tmp_path):
    sub_gen = SubtitleGenerator(style_preset="hormozi")
    cand = HighlightCandidate(
        candidate_id="c_hormozi",
        video_id="v_hormozi",
        start_seconds=0.0,
        end_seconds=10.0,
        duration_seconds=10.0,
        score=90.0,
        breakdown=ScoreBreakdown(),
        hook_title="Hormozi Kinetic Test",
    )
    words = [
        WordTimestamp(word="The", start=0.5, end=0.8),
        WordTimestamp(word="infamous", start=0.9, end=1.4),
        WordTimestamp(word="Zodiac", start=1.5, end=2.0),
        WordTimestamp(word="killer", start=2.1, end=2.7),
    ]
    seg = TranscriptSegment(segment_id=1, start=0.5, end=2.7, text="The infamous Zodiac killer", words=words)
    transcript = Transcript(video_id="v_hormozi", language="en", duration_seconds=10.0, text="The infamous Zodiac killer", segments=[seg])

    out_ass = str(tmp_path / "hormozi.ass")
    sub_gen.generate_ass(cand, transcript, out_ass)

    assert os.path.exists(out_ass)
    with open(out_ass, "r", encoding="utf-8") as f:
        content = f.read()

    # Verify Anton font (shipped stand-in for Impact), uppercase conversion, and bounce animations
    assert "Style: Default,Anton," in content
    assert r"\fscx" in content  # Bounce animation tag
    assert "KILLER" in content     # Uppercase styling
    assert r"\c&H002020FF&" in content  # Danger crimson red for 'KILLER'
    assert r"\c&H0000D7FF&" in content  # Mystery gold for 'ZODIAC'


def test_beast_bounce_rapid_chunks(tmp_path):
    sub_gen = SubtitleGenerator(style_preset="beast_bounce")
    assert sub_gen.chunk_size == 2
    assert sub_gen.highlight_color == "&H0033FF00"  # Lime Green
    assert sub_gen.bounce_animation is True
    assert sub_gen.uppercase is True


def test_nvenc_graceful_cpu_fallback(tmp_path):
    """Verifies that FFmpegRenderer gracefully falls back to libx264 if NVENC fails."""
    from unittest.mock import patch, MagicMock

    renderer = FFmpegRenderer(allow_synthetic=False)
    cand = HighlightCandidate(
        candidate_id="c_nvenc",
        video_id="v_nvenc",
        start_seconds=0.0,
        end_seconds=5.0,
        duration_seconds=5.0,
        score=85.0,
        breakdown=ScoreBreakdown(),
        hook_title="NVENC Fallback Test",
    )
    profile = RenderProfile(vcodec="h264_nvenc", layout_mode="blur_background")

    dummy_src = tmp_path / "source.mp4"
    dummy_src.write_bytes(b"dummy source video content for test")

    temp_target = str(tmp_path / "out" / "clip.tmp.mp4")

    # Mock subprocess.run: 1st call (NVENC) fails with returncode 1, 2nd call (CPU libx264) succeeds
    call_count = [0]
    def mock_subprocess_run(cmd, *args, **kwargs):
        call_count[0] += 1
        res = MagicMock()
        if call_count[0] == 1:
            res.returncode = 1
            res.stderr = "Unknown encoder 'h264_nvenc'"
            return res
        else:
            # CPU fallback call creates output file
            out_file = kwargs.get("output_path") or cmd[-1]
            os.makedirs(os.path.dirname(os.path.abspath(out_file)), exist_ok=True)
            with open(out_file, "wb") as f:
                f.write(b"rendered_via_cpu_fallback_x264")
            res.returncode = 0
            res.stderr = ""
            return res

    with patch("subprocess.run", side_effect=mock_subprocess_run):
        rendered = renderer.render_clip(
            source_path=str(dummy_src),
            candidate=cand,
            profile=profile,
            output_dir=str(tmp_path / "out"),
        )
        assert os.path.exists(rendered.file_path)
        assert call_count[0] == 2  # Proves that initial NVENC failed and CPU fallback was called!

