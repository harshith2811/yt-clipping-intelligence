"""
Dependency-free OpenCV heuristics for detecting on-screen text overlays and
burned-in subtitles so vertical 9:16 renders can:
1. Switch shots with wide banner/title text to a full-frame layout instead of
   slicing through the text (e.g. "PLAYER 67 ELIMINATED").
2. Skip burning our own captions when the source video already has burned-in
   subtitles in the lower band.
"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple
import cv2
import numpy as np

# Downscale target width for fast per-frame detection (~1-3 ms/frame on CPU).
_DETECT_MAX_WIDTH = 640

# A text box is considered a candidate banner/subtitle line when its height falls
# inside this fraction of frame height.
_MIN_BOX_H_FRAC = 0.028
_MAX_BOX_H_FRAC = 0.19

# Minimum horizontal width of a text band relative to the frame width.
_MIN_WIDE_TEXT_W_FRAC = 0.30
_MIN_SUBTITLE_W_FRAC = 0.16
_MAX_SUBTITLE_W_FRAC = 0.88

# Bottom band searched for burned-in subtitles (fraction of frame height).
_SUBTITLE_BAND_TOP = 0.65
_SUBTITLE_BAND_BOTTOM = 0.96

# Maximum allowed horizontal offset of a subtitle box center from frame center.
_SUBTITLE_MAX_CENTER_OFFSET = 0.22


def _resize_gray(frame: np.ndarray) -> Tuple[np.ndarray, float]:
    """Converts BGR/gray frame to grayscale resized to at most ``_DETECT_MAX_WIDTH`` px wide."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    h, w = gray.shape[:2]
    if w <= 0 or h <= 0:
        return gray, 1.0
    if w > _DETECT_MAX_WIDTH:
        scale = _DETECT_MAX_WIDTH / float(w)
        small = cv2.resize(gray, (_DETECT_MAX_WIDTH, max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)
        return small, scale
    return gray, 1.0


def _stroke_stats(gray: np.ndarray, x: int, y: int, bw: int, bh: int) -> Tuple[int, float, float]:
    """Returns (horizontal_transitions, contrast_span, edge_fill) inside a candidate box.

    Graphic text has crisp light/dark polarity (high p95-p5 contrast) and multiple
    alternating vertical strokes along its horizontal centerline, unlike solid UI
    bars, skies, or smooth skin tones.
    """
    roi = gray[y : y + bh, x : x + bw]
    if roi.size == 0 or bw < 16 or bh < 6:
        return 0, 0.0, 0.0

    p5, p95 = np.percentile(roi, (5, 95))
    contrast = float(p95 - p5)
    if contrast < 90.0:
        return 0, contrast, 0.0

    mid_val = 0.5 * (float(p5) + float(p95))
    # Sample three horizontal rows around the vertical middle of the text band
    # and take the best stroke-transition count.
    best_trans = 0
    for frac in (0.35, 0.50, 0.65):
        row = roi[min(bh - 1, max(0, int(bh * frac))), :]
        binary = row > mid_val
        trans = int(np.count_nonzero(binary[1:] != binary[:-1]))
        if trans > best_trans:
            best_trans = trans

    # Measure vertical-edge density so sparse dots or a single diagonal edge fail.
    sobel_x = cv2.Sobel(roi, cv2.CV_16S, 1, 0, ksize=3)
    abs_sx = np.abs(sobel_x)
    edge_fill = float(np.count_nonzero(abs_sx > 90)) / float(roi.size)
    return best_trans, contrast, edge_fill


def _is_crisp_text_polarity(gray: np.ndarray, x: int, y: int, bw: int, bh: int) -> bool:
    """True when the box shows sharp bright-on-dark or dark-on-bright graphic text."""
    roi = gray[y : y + bh, x : x + bw]
    if roi.size == 0:
        return False
    # Burned-in captions and title overlays almost always include bright ink
    # (white/yellow/cyan convert to >= ~160 in grayscale) against a dark stroke
    # or backdrop, or dark ink against a bright card.
    hi_frac = float(np.count_nonzero(roi >= 160)) / float(roi.size)
    lo_frac = float(np.count_nonzero(roi <= 45)) / float(roi.size)
    contrast_span = float(np.percentile(roi, 95) - np.percentile(roi, 15))
    bright_on_dark = (hi_frac >= 0.06 and lo_frac >= 0.06 and contrast_span >= 110.0)
    bright_text = (hi_frac >= 0.10 and contrast_span >= 110.0)
    dark_on_light = (lo_frac >= 0.08 and float(np.count_nonzero(roi >= 210)) / float(roi.size) >= 0.12)
    return bright_on_dark or bright_text or dark_on_light


def detect_text_boxes(
    frame: Optional[np.ndarray],
    y_min_frac: float = 0.0,
    y_max_frac: float = 1.0,
    min_width_frac: float = _MIN_SUBTITLE_W_FRAC,
) -> List[Tuple[int, int, int, int]]:
    """Detects horizontal graphic text bands in ``frame`` and returns (x, y, w, h)
    boxes in the original frame's coordinate space.

    Uses Sobel-X stroke edges + horizontal morphological closing + transition and
    contrast verification (zero external dependencies beyond OpenCV and NumPy).
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        return []

    orig_h, orig_w = frame.shape[:2]
    gray, scale = _resize_gray(frame)
    gh, gw = gray.shape[:2]
    if gw < 32 or gh < 32:
        return []

    y0 = max(0, min(gh - 1, int(round(gh * y_min_frac))))
    y1 = max(y0 + 1, min(gh, int(round(gh * y_max_frac))))
    band = gray[y0:y1, :]
    if band.shape[0] < 8:
        return []

    # Horizontal gradient isolates vertical strokes of letters.
    grad_x = cv2.Sobel(band, cv2.CV_16S, 1, 0, ksize=3)
    abs_gx = cv2.convertScaleAbs(grad_x)
    _, thresh = cv2.threshold(abs_gx, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    # Require genuinely sharp edges (Otsu on a flat low-contrast frame fires on noise).
    # Use the maximum gradient instead of p98: a crisp title banner on a clean
    # background often covers less than 2% of the frame area.
    if int(abs_gx.max()) < 90:
        return []
    _, floor_mask = cv2.threshold(abs_gx, 60, 255, cv2.THRESH_BINARY)
    mask = cv2.bitwise_and(thresh, floor_mask)

    # Close horizontally to merge letters into words and short phrases without
    # merging separate vertical lines together.
    kx = max(13, int(round(gw * 0.042)))
    if kx % 2 == 0:
        kx += 1
    ky = max(3, int(round(gh * 0.008)))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kx, ky))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)

    # Remove tiny noise specks
    open_k = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 3))
    closed = cv2.morphologyEx(closed, cv2.MORPH_OPEN, open_k)

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_h = max(8, int(round(gh * _MIN_BOX_H_FRAC)))
    max_h = max(min_h + 2, int(round(gh * _MAX_BOX_H_FRAC)))
    min_w = max(24, int(round(gw * min_width_frac)))

    boxes: List[Tuple[int, int, int, int]] = []
    inv_scale = 1.0 / scale if scale > 0 else 1.0

    for cnt in contours:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        if bw < min_w or bh < min_h or bh > max_h:
            continue
        aspect = bw / float(max(bh, 1))
        if aspect < 2.2:
            continue
        # Reject sparse/jagged textured blobs that are not solid horizontal text bands.
        fill_ratio = float(cv2.contourArea(cnt)) / float(max(bw * bh, 1))
        if fill_ratio < 0.45:
            continue

        gy = y0 + by
        # Reject boxes that are pure dark/light stripes without alternating strokes.
        trans, contrast, edge_fill = _stroke_stats(gray, bx, gy, bw, bh)
        # Expect roughly >= 2-3 letters (each letter gives >= 2-4 transitions).
        min_trans = max(8, int(round(bw / max(bh * 0.85, 6.0))))
        if trans < min_trans or contrast < 100.0 or edge_fill < 0.08 or edge_fill > 0.65:
            continue
        if not _is_crisp_text_polarity(gray, bx, gy, bw, bh):
            continue

        ox = int(round(bx * inv_scale))
        oy = int(round(gy * inv_scale))
        ow = int(round(bw * inv_scale))
        oh = int(round(bh * inv_scale))
        ox = max(0, min(orig_w - 1, ox))
        oy = max(0, min(orig_h - 1, oy))
        ow = min(orig_w - ox, ow)
        oh = min(orig_h - oy, oh)
        boxes.append((ox, oy, ow, oh))

    boxes.sort(key=lambda b: (b[1], b[0]))
    return boxes


def has_wide_text_overlay(
    frame: Optional[np.ndarray],
    crop_x: Optional[int] = None,
    crop_w: Optional[int] = None,
    min_width_frac: float = _MIN_WIDE_TEXT_W_FRAC,
) -> bool:
    """True when ``frame`` contains a wide on-screen text overlay that a 9:16 crop would clip.

    If ``crop_x`` and ``crop_w`` are supplied, returns True only when the text box
    extends outside the vertical crop window (by at least 4% of the box width).
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        return False
    orig_w = int(frame.shape[1])
    if orig_w <= 0:
        return False

    boxes = detect_text_boxes(frame, y_min_frac=0.04, y_max_frac=0.96, min_width_frac=min_width_frac)
    if not boxes:
        return False

    if crop_x is None or crop_w is None or crop_w <= 0:
        return True

    # Consider text clipped if it spills past either edge of the 9:16 crop.
    left = float(crop_x)
    right = float(crop_x + crop_w)
    for bx, _by, bw, _bh in boxes:
        margin = max(6.0, bw * 0.04)
        if bx < left - margin or (bx + bw) > right + margin:
            return True
    return False


def has_bottom_subtitle_text(frame: Optional[np.ndarray]) -> bool:
    """True when ``frame`` shows horizontally centered burned-in subtitle text in the lower band."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return False
    orig_h, orig_w = frame.shape[:2]
    if orig_w <= 0 or orig_h <= 0:
        return False

    boxes = detect_text_boxes(
        frame,
        y_min_frac=_SUBTITLE_BAND_TOP,
        y_max_frac=_SUBTITLE_BAND_BOTTOM,
        min_width_frac=_MIN_SUBTITLE_W_FRAC,
    )
    frame_cx = orig_w * 0.5
    for bx, _by, bw, _bh in boxes:
        w_frac = bw / float(orig_w)
        if not (_MIN_SUBTITLE_W_FRAC <= w_frac <= _MAX_SUBTITLE_W_FRAC):
            continue
        box_cx = bx + bw * 0.5
        if abs(box_cx - frame_cx) <= orig_w * _SUBTITLE_MAX_CENTER_OFFSET:
            return True
    return False


def is_burned_in_subtitled(
    bottom_text_hits: Sequence[bool],
    min_ratio: float = 0.35,
    min_hits: int = 3,
) -> Tuple[bool, float]:
    """Summarises per-sample bottom-subtitle detections into ``(detected, ratio)``."""
    n = len(bottom_text_hits)
    if n == 0:
        return False, 0.0
    hits = sum(1 for h in bottom_text_hits if h)
    ratio = hits / float(n)
    if n < min_hits:
        return (hits >= 2 and ratio >= 0.5), round(ratio, 2)
    return (hits >= min_hits and ratio >= min_ratio), round(ratio, 2)


def detect_burned_in_subtitles_in_video(
    video_path: str,
    start_seconds: float,
    duration_seconds: float,
    num_samples: int = 12,
    min_ratio: float = 0.35,
    min_hits: int = 3,
) -> Tuple[bool, float]:
    """Lightweight check sampling ``num_samples`` evenly spaced frames across a clip window.

    Uses a single seek to the clip start followed by sequential ``grab()`` calls
    so long-GOP / 4K files are scanned once instead of re-seeking per sample.
    """
    if not video_path or duration_seconds <= 0 or num_samples <= 0:
        return False, 0.0
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return False, 0.0
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = max(1, int(duration_seconds * fps))
        start_frame = max(0, int(round(start_seconds * fps)))
        count = min(num_samples, total)
        step = max(1, total // count) if count > 0 else 1
        target_offsets = {min(total - 1, int(idx * step + step * 0.5)) for idx in range(count)}
        last_offset = max(target_offsets) if target_offsets else 0

        cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
        hits: List[bool] = []
        for offset in range(last_offset + 1):
            if offset in target_offsets:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                hits.append(has_bottom_subtitle_text(frame))
            else:
                if not cap.grab():
                    break
        return is_burned_in_subtitled(hits, min_ratio=min_ratio, min_hits=min_hits)
    finally:
        cap.release()


__all__ = [
    "detect_text_boxes",
    "has_wide_text_overlay",
    "has_bottom_subtitle_text",
    "is_burned_in_subtitled",
    "detect_burned_in_subtitles_in_video",
]
