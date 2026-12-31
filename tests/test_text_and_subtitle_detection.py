"""
Tests for dependency-free OpenCV wide-text overlay detection and burned-in
subtitle suppression (items 5 and 6).
"""

import json

import cv2
import numpy as np

from yt_clipping.contracts.models import (
    HighlightCandidate,
    RenderProfile,
    ScoreBreakdown,
    Transcript,
    TranscriptSegment,
    WordTimestamp,
)
from yt_clipping.rendering.face_tracker import shot_fit_intervals
from yt_clipping.rendering.renderer import FFmpegRenderer
from yt_clipping.rendering.text_detector import (
    detect_burned_in_subtitles_in_video,
    detect_text_boxes,
    has_bottom_subtitle_text,
    has_wide_text_overlay,
    is_burned_in_subtitled,
)


def _make_frame_with_text(
    text: str,
    org: tuple[int, int],
    font_scale: float = 2.0,
    thickness: int = 4,
    outline: bool = False,
    bg: int = 40,
    size: tuple[int, int] = (1280, 720),
) -> np.ndarray:
    w, h = size
    frame = np.full((h, w, 3), bg, dtype=np.uint8)
    if outline:
        cv2.putText(frame, text, org, cv2.FONT_HERSHEY_DUPLEX, font_scale, (0, 0, 0), thickness + 5, cv2.LINE_AA)
    cv2.putText(frame, text, org, cv2.FONT_HERSHEY_DUPLEX, font_scale, (255, 255, 255), thickness, cv2.LINE_AA)
    return frame


def test_wide_banner_detected_and_flags_crop_clipping():
    banner = _make_frame_with_text("PLAYER 67 ELIMINATED", (180, 380), font_scale=2.2, thickness=5)
    boxes = detect_text_boxes(banner)
    assert boxes, "expected wide banner text to be detected"
    # Center 9:16 crop inside 1280x720 covers roughly [437, 842] — banner spills past both edges.
    assert has_wide_text_overlay(banner, crop_x=437, crop_w=405) is True

    # Colored BGR yellow / cyan creator banner on dark background must also be caught.
    for color in ((0, 235, 255), (255, 230, 0)):
        colored = np.full((720, 1280, 3), 35, dtype=np.uint8)
        cv2.putText(colored, "WIN $1,000,000", (120, 300), cv2.FONT_HERSHEY_DUPLEX, 1.9, color, 5, cv2.LINE_AA)
        assert has_wide_text_overlay(colored, crop_x=437, crop_w=405) is True


def test_narrow_centered_text_does_not_flag_crop_clipping():
    narrow = _make_frame_with_text("YES!", (560, 380), font_scale=1.6, thickness=3)
    assert has_wide_text_overlay(narrow, crop_x=437, crop_w=405) is False


def test_blank_and_random_noise_have_no_text_false_positives():
    blank = np.zeros((720, 1280, 3), dtype=np.uint8)
    noise = np.random.default_rng(42).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
    assert detect_text_boxes(blank) == []
    assert has_wide_text_overlay(blank, crop_x=437, crop_w=405) is False
    assert has_bottom_subtitle_text(blank) is False
    assert has_wide_text_overlay(noise, crop_x=437, crop_w=405) is False
    assert has_bottom_subtitle_text(noise) is False


def test_bottom_subtitle_detection_and_aggregation():
    sub_frame = _make_frame_with_text(
        "this is burned in text",
        (310, 625),
        font_scale=1.4,
        thickness=3,
        outline=True,
        bg=55,
    )
    assert has_bottom_subtitle_text(sub_frame) is True

    # Banner in the middle of the frame must not count as bottom subtitles.
    mid_banner = _make_frame_with_text("PLAYER 67 ELIMINATED", (180, 360), font_scale=2.2, thickness=5)
    assert has_bottom_subtitle_text(mid_banner) is False

    # A single title card does not suppress captions; repeated lower-band text does.
    assert is_burned_in_subtitled([True] + [False] * 9) == (False, 0.1)
    assert is_burned_in_subtitled([True, True, True, True, False, False, False, False]) == (True, 0.5)
    assert is_burned_in_subtitled([]) == (False, 0.0)


def test_shot_fit_intervals_switches_shot_with_wide_text_even_with_face():
    ts = [i * 0.25 for i in range(16)]  # 0.0 .. 3.75 s
    focals = [640.0] * 16  # face is present the whole clip
    cuts = [0.0, 2.0]
    wide_text = [False] * 8 + [True] * 8  # second shot has wide text banner
    intervals = shot_fit_intervals(ts, focals, cuts, duration_seconds=4.0, wide_text_flags=wide_text)
    assert intervals == [[2.0, 4.0]]


def test_detect_burned_in_subtitles_in_video_sequential(tmp_path):
    sub_path = str(tmp_path / "subtitled.mp4")
    clean_path = str(tmp_path / "clean.mp4")
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")

    for path, with_subs in ((sub_path, True), (clean_path, False)):
        writer = cv2.VideoWriter(path, fourcc, 10.0, (1280, 720))
        for i in range(25):
            if with_subs:
                frame = _make_frame_with_text(
                    f"subtitle line {i}",
                    (330, 625),
                    font_scale=1.4,
                    thickness=3,
                    outline=True,
                    bg=50,
                )
            else:
                frame = np.full((720, 1280, 3), 50, dtype=np.uint8)
                cv2.circle(frame, (640, 300), 90, (180, 180, 180), -1)
            writer.write(frame)
        writer.release()

    det_sub, ratio_sub = detect_burned_in_subtitles_in_video(sub_path, 0.0, 2.5, num_samples=10)
    det_clean, ratio_clean = detect_burned_in_subtitles_in_video(clean_path, 0.0, 2.5, num_samples=10)
    assert det_sub is True and ratio_sub >= 0.8
    assert det_clean is False and ratio_clean == 0.0


def test_renderer_skips_duplicate_subtitles_and_records_manifest(tmp_path):
    class StubFramer:
        def analyze_crop_window(self, video_path, start_seconds, duration_seconds):
            return {
                "recommended_layout": "active_speaker",
                "ffmpeg_crop_filter": "crop=606:1080:336:0",
                "fit_intervals": [[0.0, 2.0]],
                "wide_text_ratio": 0.4,
                "has_burned_in_subtitles": True,
                "burned_in_subtitle_ratio": 0.75,
            }

    renderer = FFmpegRenderer(face_framer=StubFramer(), allow_synthetic=True)
    src = tmp_path / "src.mp4"
    src.write_bytes(b"fake")
    cand = HighlightCandidate(
        candidate_id="c-dup-sub",
        video_id="vid123",
        start_seconds=0.0,
        end_seconds=5.0,
        duration_seconds=5.0,
        score=80.0,
        breakdown=ScoreBreakdown(),
        hook_title="Test",
    )
    transcript = Transcript(
        video_id="vid123",
        language="en",
        duration_seconds=10.0,
        text="hello world",
        segments=[
            TranscriptSegment(
                segment_id=1,
                start=0.0,
                end=2.0,
                text="hello world",
                words=[
                    WordTimestamp(word="hello", start=0.1, end=0.5),
                    WordTimestamp(word="world", start=0.6, end=1.0),
                ],
            )
        ],
    )

    profile = RenderProfile(layout_mode="auto", burn_subtitles=True, skip_duplicate_subtitles=True)
    clip = renderer.render_clip(str(src), cand, profile, str(tmp_path / "out"), transcript=transcript)
    with open(clip.manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    assert manifest["subtitle_path"] is None
    assert manifest["subtitles_skipped_reason"] == "burned_in_subtitles_detected"
    assert manifest["burned_in_subtitle_ratio"] == 0.75
    assert manifest["wide_text_ratio"] == 0.4

    # When operator explicitly opts out, subtitles are still generated.
    profile_force = RenderProfile(layout_mode="auto", burn_subtitles=True, skip_duplicate_subtitles=False)
    clip_force = renderer.render_clip(str(src), cand, profile_force, str(tmp_path / "out2"), transcript=transcript)
    with open(clip_force.manifest_path, "r", encoding="utf-8") as f:
        manifest_force = json.load(f)
    assert manifest_force["subtitle_path"] is not None
    assert manifest_force["subtitles_skipped_reason"] is None
