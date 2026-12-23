"""
Per-shot layout for active_speaker clips.

Commentary videos mix talking heads with screenshots, charts and b-roll. A
single 9:16 crop cut the text off those shots. Shots with no trackable face or
person now show the whole frame over a blurred backdrop, and the speaker crop
is used everywhere else. Shot boundaries come from a content-change detector
that replaced a histogram check which missed most cuts.
"""

import shutil
import subprocess

import cv2
import numpy as np
import pytest

from yt_clipping.contracts.models import RenderProfile
from yt_clipping.rendering.face_tracker import FaceFocusedFramer, shot_fit_intervals
from yt_clipping.rendering.renderer import FFmpegRenderer, _span_expression

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")


def _eval(expr: str, t: float) -> float:
    env = {"gte": lambda a, b: 1.0 if a >= b else 0.0, "lt": lambda a, b: 1.0 if a < b else 0.0,
           "t": t, "__builtins__": {}}
    return float(eval(expr, env))  # noqa: S307 - expression built by our own code


# ---------------------------------------------------------------- shot decisions

def _samples(duration, fps=12.0):
    return [i / fps for i in range(int(duration * fps))]


def test_faceless_shots_become_fit_spans():
    ts = _samples(9.0)
    # shot 1 [0,3): face; shot 2 [3,6): nothing; shot 3 [6,9): face
    centers = [None if 3.0 <= t < 6.0 else 900.0 for t in ts]
    assert shot_fit_intervals(ts, centers, [0.0, 3.0, 6.0], 9.0) == [[3.0, 6.0]]


def test_all_faces_gives_no_spans_and_all_screens_gives_one():
    ts = _samples(6.0)
    assert shot_fit_intervals(ts, [800.0] * len(ts), [0.0, 2.0, 4.0], 6.0) == []
    assert shot_fit_intervals(ts, [None] * len(ts), [0.0, 2.0, 4.0], 6.0) == [[0.0, 6.0]]


def test_adjacent_fit_shots_merge():
    ts = _samples(8.0)
    centers = [None if t >= 2.0 else 700.0 for t in ts]
    assert shot_fit_intervals(ts, centers, [0.0, 2.0, 4.0, 6.0], 8.0) == [[2.0, 8.0]]


def test_sparse_detections_still_count_as_a_subject():
    ts = _samples(4.0)
    # A face found on 40% of samples is still a speaker shot (threshold is 30%).
    centers = [900.0 if i % 5 < 2 else None for i in range(len(ts))]
    assert shot_fit_intervals(ts, centers, [0.0], 4.0) == []


def test_flash_shots_do_not_flip_the_layout():
    ts = _samples(6.0)
    # A 0.25 s faceless flash inside a speaker section keeps the crop.
    centers = [None if 3.0 <= t < 3.25 else 900.0 for t in ts]
    assert shot_fit_intervals(ts, centers, [0.0, 3.0, 3.25], 6.0) == []


def test_empty_inputs():
    assert shot_fit_intervals([], [], [0.0], 5.0) == []
    assert shot_fit_intervals([0.0], [None], [0.0], 0.0) == []


# ---------------------------------------------------------------- expression + graph

def test_span_expression_is_one_inside_spans_only():
    expr = _span_expression([[1.0, 2.0], [5.0, 7.5]])
    for t, want in [(0.5, 0), (1.0, 1), (1.99, 1), (2.0, 0), (4.9, 0), (5.0, 1), (7.4, 1), (7.5, 0), (20, 0)]:
        assert _eval(expr, t) == want, t


def test_graph_without_spans_is_the_plain_speaker_crop():
    r = FFmpegRenderer()
    p = RenderProfile(layout_mode="active_speaker", enable_pacing_polish=False)
    plain = r.build_filtergraph(p, crop_override="crop=606:1080:600:0")
    assert r.build_filtergraph(p, crop_override="crop=606:1080:600:0", fit_intervals=[]) == plain
    assert "overlay" not in plain


def test_graph_with_spans_overlays_the_crop_outside_them():
    r = FFmpegRenderer()
    p = RenderProfile(layout_mode="active_speaker", enable_pacing_polish=False)
    vf = r.build_filtergraph(p, crop_override="crop=606:1080:600:0", fit_intervals=[[1.0, 2.0]])
    assert "split=3" in vf and "[fit][spk]overlay=0:0:enable=" in vf
    assert vf.endswith("[v]")


def test_adaptive_layout_can_be_turned_off():
    r = FFmpegRenderer()
    p = RenderProfile(layout_mode="active_speaker", enable_pacing_polish=False, adaptive_layout=False)
    vf = r.build_filtergraph(p, crop_override="crop=606:1080:600:0", fit_intervals=[[1.0, 2.0]])
    assert "overlay" not in vf


def test_old_plans_without_the_flag_default_to_adaptive():
    p = RenderProfile.from_dict({"layout_mode": "active_speaker"}) if hasattr(RenderProfile, "from_dict") \
        else RenderProfile(layout_mode="active_speaker")
    assert p.adaptive_layout is True


@needs_ffmpeg
def test_many_spans_stay_within_ffmpeg_limits(tmp_path):
    spans = [[i * 1.0, i * 1.0 + 0.5] for i in range(300)]
    expr = _span_expression(spans)
    res = subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:d=0.2", "-f", "lavfi",
         "-i", "color=c=red:s=320x240:d=0.2", "-filter_complex",
         f"[0:v][1:v]overlay=0:0:enable='lt({expr},0.5)'[v]", "-map", "[v]", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr[-500:]


@needs_ffmpeg
def test_render_switches_between_crop_and_full_frame(tmp_path):
    # Red 1920x1080 frame with a blue band on the far left. The speaker crop in
    # the middle sees only red; the full-frame layout shows the blue band.
    src = tmp_path / "src.mp4"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=1920x1080:r=30:d=3",
         "-vf", "drawbox=x=0:y=0:w=240:h=1080:color=blue:t=fill", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=60,
    )
    out = tmp_path / "out.mp4"
    r = FFmpegRenderer()
    p = RenderProfile(layout_mode="active_speaker", enable_pacing_polish=False, burn_subtitles=False)
    cmd = r.build_ffmpeg_command(str(src), 0.0, 3.0, p, str(out), None, "crop=606:1080:656:0",
                                 fit_intervals=[[1.0, 2.0]])
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)

    cap = cv2.VideoCapture(str(out))
    frames = {}
    for i in range(90):
        ok, fr = cap.read()
        if not ok:
            break
        if i in (15, 45, 75):
            frames[i] = fr
    cap.release()
    assert set(frames) == {15, 45, 75}

    def left_middle_bgr(fr):
        return fr[960, 40].astype(int)

    for i in (15, 75):  # crop: all red
        b, g, rr = left_middle_bgr(frames[i])
        assert rr > 150 and b < 100, (i, b, g, rr)
    b, g, rr = left_middle_bgr(frames[45])  # full frame: blue band visible
    assert b > 150 and rr < 100, (b, g, rr)


# ---------------------------------------------------------------- cut detection

@needs_ffmpeg
def test_cut_detector_finds_hard_cuts_and_ignores_motion(tmp_path):
    src = tmp_path / "cuts.mp4"
    # 1 s of moving test pattern, then hard cuts between flat colours at 1, 2 and 3 s.
    subprocess.run(
        [FFMPEG, "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=1",
         "-f", "lavfi", "-i", "color=c=navy:s=640x360:r=24:d=1",
         "-f", "lavfi", "-i", "color=c=orange:s=640x360:r=24:d=1",
         "-f", "lavfi", "-i", "color=c=green:s=640x360:r=24:d=1",
         "-filter_complex", "[0][1][2][3]concat=n=4:v=1[v]", "-map", "[v]", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=60,
    )
    framer = FaceFocusedFramer(sample_fps=12.0)
    framer.yunet = None
    framer.face_cascade = None
    framer.subject_segmenter = None
    res = framer.analyze_crop_window(str(src), start_seconds=0.0, duration_seconds=4.0)
    cuts = [c for c in res["trajectory"]["scene_cuts"] if c > 0]
    assert len(cuts) == 3, cuts
    for want, got in zip((1.0, 2.0, 3.0), cuts):
        assert abs(got - want) <= 0.1, cuts
    # Nothing was trackable, so the whole clip is one full-frame span.
    assert res["fit_intervals"] == [[0.0, pytest.approx(4.0, abs=0.1)]]


@needs_ffmpeg
def test_cuts_land_on_their_exact_frame_with_ffmpeg_timing(tmp_path):
    # NTSC rate, a hard cut on frame 49, and a start time that is not on a frame
    # boundary. Times must match FFmpeg's `-ss 0.5` timeline (first frame is the
    # one at or after 0.5 s), and a cut on a skipped frame must not slip to the
    # next sample. Both used to make layout switches lag by a frame.
    fps = 24000 / 1001
    src = tmp_path / "ntsc_cut.mp4"
    subprocess.run(
        [FFMPEG, "-v", "error", "-y",
         "-f", "lavfi", "-i", f"color=c=navy:s=640x360:r=24000/1001:d={49 / fps:.6f}",
         "-f", "lavfi", "-i", "color=c=orange:s=640x360:r=24000/1001:d=2",
         "-filter_complex", "[0][1]concat=n=2:v=1[v]", "-map", "[v]", "-pix_fmt", "yuv420p", str(src)],
        check=True, timeout=60,
    )
    cap = cv2.VideoCapture(str(src))
    frames = []
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        frames.append(int(fr[180, 320, 2]) > 128)  # orange has high red
    cap.release()
    cut_frame = frames.index(True)

    framer = FaceFocusedFramer(sample_fps=12.0)
    framer.yunet = None
    framer.face_cascade = None
    framer.subject_segmenter = None
    for start in (0.5, 0.52):
        res = framer.analyze_crop_window(str(src), start_seconds=start, duration_seconds=3.0)
        cuts = [c for c in res["trajectory"]["scene_cuts"] if c > 0]
        assert len(cuts) == 1, cuts
        assert abs(cuts[0] - (cut_frame / fps - start)) < 0.5 / fps, (start, cuts, cut_frame)


def test_crop_jumps_on_the_cut_not_the_next_sample():
    from yt_clipping.rendering.trajectory import ConstrainedTrajectoryOptimizer, TrajectoryConfig

    ts = [i / 12.0 for i in range(48)]
    centers = [400.0 if t < 2.0 else 1500.0 for t in ts]
    cut = 1.96  # between the samples at 1.9167 and 2.0
    opt = ConstrainedTrajectoryOptimizer(TrajectoryConfig(canvas_width=1920, crop_width=606, crop_height=1080))
    res = opt.optimize(centers, timestamps=ts, scene_cuts=[0.0, cut], fps=12.0, crop_width=606, crop_height=1080)
    expr = res.ffmpeg_crop_filter.split("'")[1]
    env = lambda t: {"clip": lambda x, lo, hi: min(max(x, lo), hi), "gte": lambda a, b: float(a >= b),
                     "t": t, "__builtins__": {}}
    before = eval(expr, env(cut - 0.01))  # noqa: S307
    after = eval(expr, env(cut + 0.001))  # noqa: S307
    assert before < 300 and after > 1000, (before, after)
