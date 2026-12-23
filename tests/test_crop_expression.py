"""
Camera-path expressions for the active-speaker crop.

FFmpeg 9 refuses an expression whose parse tree is about 100 levels deep. The
old builder nested one ``if()`` per camera move, so fast-cut videos failed to
render ("Failed to configure input pad on Parsed_crop_0"). These tests pin the
flat, grouped form and check FFmpeg really accepts long paths.
"""

import shutil
import subprocess

import numpy as np
import pytest

from yt_clipping.rendering.trajectory import (
    ConstrainedTrajectoryOptimizer,
    TrajectoryConfig,
    piecewise_time_expression,
)

FFMPEG = shutil.which("ffmpeg")


def _eval(expr: str, t: float) -> float:
    """Evaluates the FFmpeg expression subset we emit (clip, gte, + - * / and brackets)."""
    env = {
        "clip": lambda x, lo, hi: min(max(x, lo), hi),
        "gte": lambda a, b: 1.0 if a >= b else 0.0,
        "t": t,
        "__builtins__": {},
    }
    return float(eval(expr, env))  # noqa: S307 - expression built by our own code


def _max_bracket_depth(expr: str) -> int:
    depth = best = 0
    for ch in expr:
        if ch == "(":
            depth += 1
            best = max(best, depth)
        elif ch == ")":
            depth -= 1
    return best


def _ffmpeg_accepts(crop_filter: str, width: int = 1920, height: int = 1080) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:d=0.2",
            "-filter_complex", f"[0:v]{crop_filter}[v]", "-map", "[v]", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_follows_pans_and_cuts():
    shots = [
        [(0.0, 100.0), (1.0, 100.0), (2.0, 300.0)],  # hold, then pan right
        [(2.5, 900.0), (4.0, 900.0)],                # hard cut, then hold
    ]
    expr = piecewise_time_expression(shots, tolerance=0.5)
    assert expr is not None
    assert _eval(expr, 0.0) == pytest.approx(100)
    assert _eval(expr, 1.0) == pytest.approx(100)
    assert _eval(expr, 1.5) == pytest.approx(200)
    assert _eval(expr, 2.0) == pytest.approx(300)
    assert _eval(expr, 2.49) == pytest.approx(300)  # holds until the cut
    assert _eval(expr, 2.5) == pytest.approx(900)
    assert _eval(expr, 10.0) == pytest.approx(900)


def test_empty_input_returns_none():
    assert piecewise_time_expression([]) is None
    assert piecewise_time_expression([[]]) is None


def test_simplification_stays_within_tolerance():
    ts = np.linspace(0.0, 10.0, 301)
    xs = 600.0 + 200.0 * np.sin(ts)
    expr = piecewise_time_expression([list(zip(ts.tolist(), xs.tolist()))], tolerance=4.0)
    assert expr is not None
    assert expr.count("clip(") < 100  # far fewer keyframes than samples
    for t, x in zip(ts, xs):
        assert abs(_eval(expr, float(t)) - x) <= 4.0 + 1.0  # rounding to whole pixels


def test_many_shots_stay_shallow():
    shots = [[(i * 0.5, 100.0 + (i % 2) * 800.0), (i * 0.5 + 0.4, 100.0 + (i % 2) * 800.0)] for i in range(600)]
    expr = piecewise_time_expression(shots)
    assert expr is not None
    assert _max_bracket_depth(expr) <= 8
    for i in (0, 1, 2, 299, 598, 599):
        assert _eval(expr, i * 0.5 + 0.1) == pytest.approx(100.0 + (i % 2) * 800.0)


def test_length_cap_coarsens_instead_of_growing():
    ts = np.linspace(0.0, 120.0, 3000)
    rng = np.random.default_rng(7)
    xs = 600.0 + np.cumsum(rng.normal(0.0, 6.0, ts.size))
    expr = piecewise_time_expression([list(zip(ts.tolist(), xs.tolist()))], tolerance=1.0, max_chars=4000)
    assert expr is not None
    assert len(expr) <= 4000


@pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")
def test_ffmpeg_accepts_long_fast_cut_path():
    # 240 alternating shots over two minutes: the old nested form failed past ~100.
    shots = [[(i * 0.5, 100.0 + (i % 2) * 1000.0), (i * 0.5 + 0.45, 100.0 + (i % 2) * 1000.0)] for i in range(240)]
    expr = piecewise_time_expression(shots)
    res = _ffmpeg_accepts(f"crop=606:1080:'{expr}':0")
    assert res.returncode == 0, res.stderr[-500:]


@pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")
def test_optimizer_filter_renders_for_jumpy_footage():
    # Detections that hop between two people every few samples with scene cuts,
    # like a fast-edited commentary video. Before the fix this produced >100
    # nested if() calls and FFmpeg refused the graph.
    fps = 12.0
    n = int(60 * fps)
    ts = [i / fps for i in range(n)]
    centers, cuts = [], []
    for i in range(n):
        shot = i // 18
        if i % 18 == 0 and i > 0:
            cuts.append(ts[i])
        base = 400.0 if shot % 2 == 0 else 1500.0
        centers.append(base + 60.0 * np.sin(i / 5.0))
    opt = ConstrainedTrajectoryOptimizer(TrajectoryConfig(canvas_width=1920, crop_width=606, crop_height=1080))
    res = opt.optimize(centers, timestamps=ts, scene_cuts=cuts, fps=fps, crop_width=606, crop_height=1080)
    assert res.is_dynamic_pan
    assert "if(" not in res.ffmpeg_crop_filter
    run = _ffmpeg_accepts(res.ffmpeg_crop_filter)
    assert run.returncode == 0, run.stderr[-500:]

    expr = res.ffmpeg_crop_filter.split("'")[1]
    for t, x in zip(res.timestamps[5::40], res.smoothed_crop_x[5::40]):
        assert abs(_eval(expr, float(t)) - float(x)) <= 6.0
