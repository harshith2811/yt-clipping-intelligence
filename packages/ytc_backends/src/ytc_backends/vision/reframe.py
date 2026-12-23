"""9:16 reframing: face detections -> smooth camera path -> FFmpeg crop expression.

Small movements are ignored (deadband) or followed with EMA smoothing and a velocity
limit; a large jump (a cut to another speaker) that is confirmed by the next sample
snaps instantly. The resulting path drives the crop filter itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

OUT_W, OUT_H = 1080, 1920
#: Keeps the filter expression well inside FFmpeg's limits.
MAX_KEYFRAMES = 80


@dataclass(frozen=True)
class Keyframe:
    t: float
    x: int


def _centers(detections: Sequence[Dict[str, Any]]) -> List[Tuple[float, float]]:
    """(time, score-weighted face centre) for every sample that has a face."""
    points: List[Tuple[float, float]] = []
    for sample in sorted(detections, key=lambda d: float(d.get("t", 0.0))):
        faces = [(f["box"][0] + f["box"][2] / 2.0, float(f.get("score", 1.0))) for f in sample.get("faces", [])]
        weight = sum(s for _, s in faces)
        if weight > 0:
            points.append((float(sample.get("t", 0.0)), sum(c * s for c, s in faces) / weight))
    return points


def build_camera_path(
    points: Sequence[Tuple[float, float]],
    crop_width: int,
    max_x: int,
    *,
    smoothing: float,
    deadband_px: float,
    max_velocity_px_s: float,
    snap_px: float,
) -> List[Keyframe]:
    def to_x(center: float) -> int:
        return max(0, min(max_x, int(round(center - crop_width / 2.0)))) // 2 * 2

    path: List[Keyframe] = []
    center: Optional[float] = None
    previous_t = 0.0
    for index, (t, raw) in enumerate(points):
        if center is None:
            center = raw
        else:
            delta = raw - center
            following = points[index + 1][1] if index + 1 < len(points) else raw
            if abs(delta) >= snap_px and abs(following - raw) < snap_px:
                # Confirmed cut: hold the old framing until just before, then jump.
                path.append(Keyframe(max(previous_t, t - 0.04), to_x(center)))
                center = raw
            elif deadband_px < abs(delta) < snap_px:
                step = (1.0 - smoothing) * delta
                limit = max_velocity_px_s * max(t - previous_t, 0.0)
                center += max(-limit, min(limit, step))
        path.append(Keyframe(t, to_x(center)))
        previous_t = t
    return path


def _simplify(path: Sequence[Keyframe], tolerance: float) -> List[Keyframe]:
    """Ramer-Douglas-Peucker on (t, x): drops points that lie on the line between their neighbours."""
    if len(path) < 3:
        return list(path)
    first, last = path[0], path[-1]
    span = last.t - first.t
    worst, at = 0.0, 0
    for i in range(1, len(path) - 1):
        expected = first.x + (last.x - first.x) * ((path[i].t - first.t) / span if span > 0 else 0.0)
        if abs(path[i].x - expected) > worst:
            worst, at = abs(path[i].x - expected), i
    if worst <= tolerance:
        return [first, last]
    return _simplify(path[: at + 1], tolerance)[:-1] + _simplify(path[at:], tolerance)


def crop_x_expression(path: Sequence[Keyframe]) -> str:
    """Piecewise-linear x(t) as a flat sum, so it never hits the parser's nesting limit."""
    terms = [str(path[0].x)]
    for a, b in zip(path, path[1:]):
        if b.x != a.x:
            duration = max(b.t - a.t, 0.001)
            terms.append(f"{b.x - a.x:+d}*clip((t-{a.t:.3f})/{duration:.3f},0,1)")
    return "".join(terms)


def compute_smart_crop_9x16(
    video_width: int,
    video_height: int,
    detections: List[Dict[str, Any]],
    smoothing_factor: float = 0.6,
    deadband_px: float = 25.0,
    max_velocity_px_s: float = 400.0,
    snap_fraction: float = 0.6,
    start_s: float = 0.0,
) -> Dict[str, Any]:
    """Crop window and filter. ``start_s`` is the clip's start when the render seeks into the source."""
    crop_w = int(round(video_height * 9 / 16)) // 2 * 2
    crop_h = video_height // 2 * 2
    if video_width <= crop_w:
        return {
            "crop_w": video_width, "crop_h": video_height, "crop_x": 0, "crop_y": 0, "trajectory": [],
            "filter": f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease,"
                      f"pad={OUT_W}:{OUT_H}:(ow-iw)/2:(oh-ih)/2:black",
        }
    max_x = video_width - crop_w
    path = build_camera_path(
        _centers(detections), crop_w, max_x, smoothing=smoothing_factor, deadband_px=deadband_px,
        max_velocity_px_s=max_velocity_px_s, snap_px=snap_fraction * crop_w,
    )
    path = [Keyframe(k.t - start_s, k.x) for k in path] or [Keyframe(0.0, max_x // 2 // 2 * 2)]
    tolerance = 2.0
    simplified = _simplify(path, tolerance)
    while len(simplified) > MAX_KEYFRAMES:
        tolerance *= 2
        simplified = _simplify(path, tolerance)
    expression = crop_x_expression(simplified)
    moving = len({k.x for k in simplified}) > 1
    return {
        "crop_w": crop_w, "crop_h": crop_h, "crop_x": simplified[0].x, "crop_y": 0,
        "trajectory": [{"t": round(k.t, 3), "crop_x": k.x} for k in simplified],
        "filter": f"crop={crop_w}:{crop_h}:" + (f"'{expression}'" if moving else str(simplified[0].x))
                  + f":0,scale={OUT_W}:{OUT_H}",
    }
