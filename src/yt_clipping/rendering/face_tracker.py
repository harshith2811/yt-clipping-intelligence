"""
Active-Speaker Detection and Dynamic Video Framing Engine using OpenCV.
Produces portrait (9:16) crops from landscape footage with:
1. Frame sampling across candidate time windows.
2. Multi-face detection with YuNet, Haar Cascade, and YOLOv8 fallbacks.
3. Constrained 1D kinematic camera trajectory optimization (AutoFlip-inspired).
4. Legacy EMA temporal smoothing fallback.
5. Scene-boundary aware crop stabilization and jump cut reset.
6. Deterministic, safe center-crop fallback.
"""

from typing import List, Tuple, Optional, Dict, Any, Sequence
import math
import os
import cv2
import numpy as np

# Re-export trajectory symbols for 100% backward compatibility
from .trajectory import (
    TrajectoryConfig,
    KinematicSegment,
    TrajectoryResult,
    ConstrainedTrajectoryOptimizer,
    piecewise_time_expression,
    solveh_banded,
)
from .text_detector import (
    has_bottom_subtitle_text,
    has_wide_text_overlay,
    is_burned_in_subtitled,
)


def is_two_person_frame(boxes: Sequence[Tuple[float, float, float, float]], min_spread: float) -> bool:
    """True when a frame holds two main people far enough apart to stack.

    ``boxes`` are (x, y, w, h). Split screen suits a two-shot (a podcast or an
    interview), not a crowd: a line of contestants also has faces at both
    edges, and stacking two halves of it shows the same people twice. So a
    frame counts only when exactly two people are prominent: the second
    largest is at least half the area of the largest, and no third is.
    """
    if len(boxes) < 2:
        return False
    ranked = sorted(boxes, key=lambda b: float(b[2]) * float(b[3]), reverse=True)
    top_area = float(ranked[0][2]) * float(ranked[0][3])
    if top_area <= 0:
        return False
    prominent = [b for b in ranked if float(b[2]) * float(b[3]) >= 0.5 * top_area]
    if len(prominent) != 2:
        return False
    centers = sorted(float(b[0]) + float(b[2]) / 2.0 for b in prominent)
    return (centers[1] - centers[0]) > min_spread


class FaceFocusedFramer:
    """
    Computes smooth, face-focused 9:16 crop coordinates from source video.
    Supports high-framerate sampling (12-15 FPS), false-positive artifact rejection,
    AutoFlip-inspired constrained trajectory optimization, and intelligent layout routing.
    """

    def __init__(
        self,
        sample_fps: float = 12.0,
        ema_alpha: float = 0.20,
        scene_jump_threshold: float = 0.35,  # Fraction of width jump to trigger cut reset
        yunet_model_path: Optional[str] = None,
        smoothing_mode: str = "constrained",  # "constrained" (default) or "ema"
        max_pan_velocity: float = 450.0,
        max_pan_acceleration: float = 750.0,
        deadband_px: float = 24.0,
        optimizer_config: Optional[TrajectoryConfig] = None,
        min_face_ratio: float = 0.045,  # Min face dimension as fraction of frame height
        scene_cut_score: float = 20.0,  # Mean HSV change (0-255) between consecutive frames that marks a cut
    ):
        self.sample_fps = max(1.0, float(sample_fps))
        self.ema_alpha = ema_alpha
        self.scene_jump_threshold = scene_jump_threshold
        self.smoothing_mode = smoothing_mode.lower()
        self.max_pan_velocity = max_pan_velocity
        self.max_pan_acceleration = max_pan_acceleration
        self.deadband_px = deadband_px
        self.min_face_ratio = min_face_ratio
        self.scene_cut_score = float(scene_cut_score)
        self.model_type = "haar_cascade"

        # Initialize Trajectory Optimizer if constrained mode
        if self.smoothing_mode == "constrained":
            self.optimizer = ConstrainedTrajectoryOptimizer(
                config=optimizer_config
                or TrajectoryConfig(
                    max_velocity=max_pan_velocity,
                    max_acceleration=max_pan_acceleration,
                    deadband_px=deadband_px,
                    scene_cut_threshold=scene_jump_threshold,
                )
            )
        else:
            self.optimizer = None

        # 1. Initialize deep learning YuNet face detector if ONNX weights exist
        self.yunet = None
        yunet_candidates = [
            yunet_model_path,
            "models/face_detection_yunet_2023mar.onnx",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../models/face_detection_yunet_2023mar.onnx")),
        ]
        for yp in yunet_candidates:
            if yp and os.path.exists(yp):
                try:
                    self.yunet = cv2.FaceDetectorYN.create(
                        model=os.path.abspath(yp),
                        config="",
                        input_size=(320, 320),
                        score_threshold=0.55,
                        nms_threshold=0.3,
                        top_k=5000,
                    )
                    self.model_type = "yunet_onnx"
                    break
                except Exception:
                    pass

        # 2. Initialize Haar cascade detector bundled with OpenCV as reliable fallback
        self.face_cascade = None
        try:
            if hasattr(cv2, "CascadeClassifier") and hasattr(cv2, "data") and hasattr(cv2.data, "haarcascades"):
                cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
                if os.path.exists(cascade_path):
                    self.face_cascade = cv2.CascadeClassifier(cascade_path)
        except Exception:
            self.face_cascade = None

        # 3. Initialize deep learning YOLOv8 instance segmenter & subject finder
        self.subject_segmenter = None
        try:
            from .subject_segmenter import SubjectSegmenter
            self.subject_segmenter = SubjectSegmenter(device="cpu")
        except Exception:
            pass

    def analyze_crop_window(
        self,
        video_path: str,
        start_seconds: float,
        duration_seconds: float,
        target_aspect_ratio: float = 9.0 / 16.0,
    ) -> Dict[str, Any]:
        """
        Samples frames from video over [start_seconds, start_seconds + duration_seconds],
        detects face regions, and computes smoothed crop boundaries.
        Returns crop specifications compatible with FFmpeg crop filters.
        """
        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return self._center_crop_fallback(1920, 1080, target_aspect_ratio)

        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1920
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1080
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0

        # Target crop dimensions (guaranteed even numbers)
        crop_h = src_h if src_h % 2 == 0 else src_h - 1
        crop_w = int(crop_h * target_aspect_ratio)
        if crop_w % 2 != 0:
            crop_w -= 1
        crop_w = min(crop_w, src_w)

        # Default center crop X coordinate
        center_x = max(0, (src_w - crop_w) // 2)
        if center_x % 2 != 0:
            center_x -= 1

        # Sample by time, not by an integer frame step: int(23.98 / 12) is 1,
        # which sampled every frame and halved the optimizer's real limits.
        sample_interval = 1.0 / self.sample_fps
        effective_sample_fps = min(self.sample_fps, float(fps))
        next_sample_t = 0.0
        # First frame at or after the requested start, the frame FFmpeg's
        # `-ss start` renders first. int() landed up to a frame early, which
        # shifted every timestamp (28 ms on a 23.98 fps clip at 72.6 s) and
        # made layout switches and crop cuts lag the real cut by a frame.
        start_frame = int(math.ceil(start_seconds * fps - 1e-6))
        total_frames = int(duration_seconds * fps)

        cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

        current_smoothed_x = float(center_x)
        face_detected_count = 0
        subject_detected_count = 0
        multi_subject_count = 0
        num_samples = 0

        detected_x_positions: List[float] = []
        smoothed_x_positions: List[float] = []
        time_positions: List[Tuple[float, float]] = []

        # Sequence containers for constrained trajectory optimizer
        sample_timestamps: List[float] = []
        raw_focal_centers: List[Optional[float]] = []
        wide_text_flags: List[bool] = []
        bottom_text_flags: List[bool] = []

        # Shot boundary tracking via histogram correlation
        prev_thumb: Optional[np.ndarray] = None
        scene_cuts: List[float] = [0.0]

        # Keyframe decimation optimization for high sample rates (> 6.0 FPS)
        last_known_focal_x: Optional[float] = None
        last_wide_text = False
        last_bottom_text = False
        has_previous_result = False
        decimate_step = 2 if self.sample_fps > 6.0 else 1

        def check_cut(image: np.ndarray, t_now: float) -> bool:
            # Scene cut detection on every decoded frame: mean HSV change on a
            # 96x54 thumbnail (the content score PySceneDetect uses). The old
            # 32-bin histogram correlation found 8 of ~18 cuts in a fast-cut
            # 58 s clip; this finds all 18. Hue is circular: take the short way.
            nonlocal prev_thumb
            thumb = cv2.cvtColor(
                cv2.resize(image, (96, 54), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV
            ).astype(np.float32)
            found = False
            if prev_thumb is not None:
                diff = np.abs(thumb - prev_thumb)
                diff[..., 0] = np.minimum(diff[..., 0], 180.0 - diff[..., 0])
                if float(diff.mean()) > self.scene_cut_score and (t_now - scene_cuts[-1]) >= 0.4:
                    scene_cuts.append(t_now)
                    found = True
            prev_thumb = thumb
            return found

        pending_cut = False
        for i in range(total_frames):
            t_rel = (start_frame + i) / fps - start_seconds
            if t_rel + 1e-6 < next_sample_t:
                # Skipped frame: no detectors, but still check for a cut so it
                # is placed on its exact frame rather than the next sample.
                if not cap.grab():
                    break
                ok_skip, skipped = cap.retrieve()
                if ok_skip and skipped is not None and check_cut(skipped, t_rel):
                    pending_cut = True
                continue
            next_sample_t += sample_interval
            if next_sample_t <= t_rel:
                next_sample_t = t_rel + sample_interval

            ret, frame = cap.read()
            if not ret or frame is None:
                break

            num_samples += 1
            sample_timestamps.append(t_rel)

            is_scene_cut = check_cut(frame, t_rel) or pending_cut
            pending_cut = False

            # Detect focal point
            focal_x = None
            run_detection = (num_samples == 1) or is_scene_cut or (num_samples % decimate_step == 0)

            if not run_detection and has_previous_result:
                # Reuse the latest detection, including a miss: on screen-only
                # shots re-running the whole detector chain every sample was
                # most of the analysis time.
                focal_x = last_known_focal_x
                if focal_x is not None:
                    face_detected_count += 1
                    subject_detected_count += 1
            else:
                # 1. Primary: YuNet Deep Learning Face Detector
                if self.yunet is not None:
                    try:
                        h_orig, w_orig = frame.shape[:2]
                        infer_scale = 1.0
                        if w_orig > 960:
                            infer_scale = 960.0 / float(w_orig)
                            small_yunet = cv2.resize(frame, (0, 0), fx=infer_scale, fy=infer_scale)
                        else:
                            small_yunet = frame

                        self.yunet.setInputSize((small_yunet.shape[1], small_yunet.shape[0]))
                        _, faces = self.yunet.detect(small_yunet)
                        if faces is not None and len(faces) > 0:
                            if infer_scale != 1.0:
                                faces = faces / infer_scale
                            # Filter out micro-artifacts (avatars, browser icons, UI buttons)
                            min_dim = float(h_orig) * self.min_face_ratio
                            valid_faces = [f for f in faces if f[2] >= min_dim and f[3] >= min_dim]
                            if valid_faces:
                                best_face = max(valid_faces, key=lambda f: f[2] * f[3])
                                fx = int(best_face[0] + best_face[2] / 2.0)
                                focal_x = fx
                                face_detected_count += 1
                                subject_detected_count += 1
                                if is_two_person_frame([tuple(f[:4]) for f in valid_faces], crop_w * 0.75):
                                    multi_subject_count += 1
                    except Exception:
                        pass

                # 2. Secondary: Haar cascade, only when YuNet is unavailable. On 540
                # sampled frames its extra hits over YuNet were false positives
                # (belts, knees, logos, screens), at ~100-150 ms a call.
                if focal_x is None and self.face_cascade is not None and self.yunet is None:
                    scale = 0.5
                    small_frame = cv2.resize(frame, (0, 0), fx=scale, fy=scale)
                    gray = cv2.cvtColor(small_frame, cv2.COLOR_BGR2GRAY)
                    min_face_px = max(45, int(src_h * self.min_face_ratio))
                    faces = self.face_cascade.detectMultiScale(
                        gray,
                        scaleFactor=1.15,
                        minNeighbors=5,
                        minSize=(int(min_face_px * scale), int(min_face_px * scale)),
                    )
                    if len(faces) > 0:
                        valid_haar = [f for f in faces if (f[2] / scale) >= min_face_px and (f[3] / scale) >= min_face_px]
                        if valid_haar:
                            best_face = max(valid_haar, key=lambda f: f[2] * f[3])
                            fx = int((best_face[0] + best_face[2] / 2.0) / scale)
                            focal_x = fx
                            face_detected_count += 1
                            subject_detected_count += 1

                # 3. Tertiary: YOLOv8 Person & Subject Saliency
                if focal_x is None and self.subject_segmenter is not None:
                    try:
                        subjects = self.subject_segmenter.detect_subjects(frame)
                        if subjects:
                            subject_detected_count += 1
                            subject_boxes = [
                                (s["center_x"] - s["width"] / 2.0, 0.0, s["width"], s["height"]) for s in subjects
                            ]
                            if is_two_person_frame(subject_boxes, crop_w * 0.80):
                                multi_subject_count += 1
                            best_subj = max(subjects, key=lambda s: s["width"] * s["height"])
                            focal_x = int(best_subj["center_x"])
                    except Exception:
                        pass

                last_known_focal_x = focal_x
                est_crop_x = (
                    max(0, min(int(focal_x) - (crop_w // 2), src_w - crop_w))
                    if focal_x is not None
                    else center_x
                )
                last_wide_text = has_wide_text_overlay(frame, crop_x=est_crop_x, crop_w=crop_w)
                last_bottom_text = has_bottom_subtitle_text(frame)
                has_previous_result = True

            raw_focal_centers.append(focal_x)
            wide_text_flags.append(last_wide_text)
            bottom_text_flags.append(last_bottom_text)

            # Legacy EMA calculation
            if focal_x is not None:
                target_x = max(0, min(focal_x - (crop_w // 2), src_w - crop_w))
                jump_fraction = abs(target_x - current_smoothed_x) / float(src_w)
                if jump_fraction > self.scene_jump_threshold:
                    current_smoothed_x = float(target_x)
                else:
                    current_smoothed_x = (self.ema_alpha * target_x) + ((1.0 - self.ema_alpha) * current_smoothed_x)

                detected_x_positions.append(float(target_x))
                time_positions.append((t_rel, float(target_x)))
            else:
                current_smoothed_x = (0.05 * center_x) + (0.95 * current_smoothed_x)

            clamped_x = max(0.0, min(current_smoothed_x, float(src_w - crop_w)))
            smoothed_x_positions.append(clamped_x)

        cap.release()

        trajectory_dict = None

        if self.smoothing_mode == "constrained" and self.optimizer is not None:
            opt_res = self.optimizer.optimize(
                raw_centers=raw_focal_centers,
                timestamps=sample_timestamps,
                scene_cuts=scene_cuts,
                canvas_width=src_w,
                crop_width=crop_w,
                crop_height=crop_h,
                fps=effective_sample_fps,
            )
            median_x = int(np.median(opt_res.smoothed_crop_x)) if len(opt_res.smoothed_crop_x) > 0 else center_x
            if median_x % 2 != 0:
                median_x = max(0, median_x - 1)
            crop_filter = opt_res.ffmpeg_crop_filter
            is_dynamic_pan = opt_res.is_dynamic_pan
            trajectory_dict = opt_res.to_dict()
        else:
            # Legacy EMA path
            if smoothed_x_positions:
                median_x = int(np.median(smoothed_x_positions))
            else:
                median_x = center_x
            if median_x % 2 != 0:
                median_x = max(0, median_x - 1)

            dynamic_crop_filter = None
            if len(scene_cuts) >= 3 and len(time_positions) >= 2:
                shot_crops = []
                for s_idx in range(len(scene_cuts) - 1):
                    t_s = scene_cuts[s_idx]
                    t_e = scene_cuts[s_idx + 1]
                    pts = [x for t_pos, x in time_positions if t_s <= t_pos <= t_e]
                    sx = int(np.median(pts)) if pts else median_x
                    sx = sx if sx % 2 == 0 else max(0, sx - 1)
                    sx = max(0, min(sx, src_w - crop_w))
                    shot_crops.append((t_s, t_e, sx))

                min_x = min(x for _, _, x in shot_crops)
                max_x = max(x for _, _, x in shot_crops)
                if (max_x - min_x) >= (src_w * 0.10):
                    expr = piecewise_time_expression([[(t_s, x), (t_e, x)] for t_s, t_e, x in shot_crops])
                    if expr is not None:
                        dynamic_crop_filter = f"crop={crop_w}:{crop_h}:'{expr}':0"
            elif len(time_positions) >= 2:
                first_half = [x for t_pos, x in time_positions if t_pos < duration_seconds * 0.5]
                second_half = [x for t_pos, x in time_positions if t_pos >= duration_seconds * 0.5]
                if first_half and second_half:
                    med1 = int(np.median(first_half))
                    med2 = int(np.median(second_half))
                    med1 = med1 if med1 % 2 == 0 else max(0, med1 - 1)
                    med2 = med2 if med2 % 2 == 0 else max(0, med2 - 1)
                    if abs(med2 - med1) >= (src_w * 0.20):
                        cut_t = duration_seconds * 0.5
                        dynamic_crop_filter = f"crop={crop_w}:{crop_h}:'if(lt(t,{cut_t:.2f}),{med1},{med2})':0"

            crop_filter = dynamic_crop_filter or f"crop={crop_w}:{crop_h}:{median_x}:0"
            is_dynamic_pan = dynamic_crop_filter is not None

        face_conf = min(face_detected_count / float(max(num_samples, 1)), 1.0)
        subject_conf = min(subject_detected_count / float(max(num_samples, 1)), 1.0)
        is_multi_subj = (multi_subject_count / float(max(num_samples, 1))) >= 0.30

        has_burned_subs, burned_sub_ratio = is_burned_in_subtitled(bottom_text_flags)
        wide_text_ratio = round(sum(1 for flag in wide_text_flags if flag) / float(max(len(wide_text_flags), 1)), 2)

        fit_intervals = shot_fit_intervals(
            sample_timestamps,
            raw_focal_centers,
            scene_cuts,
            duration_seconds=min(float(duration_seconds), (sample_timestamps[-1] + 1.0 / effective_sample_fps)
                                 if sample_timestamps else float(duration_seconds)),
            wide_text_flags=wide_text_flags,
        )

        res: Dict[str, Any] = {
            "crop_w": crop_w,
            "crop_h": crop_h,
            "crop_x": median_x,
            "crop_y": 0,
            "tracking_confidence": round(subject_conf, 2),
            "face_detected_ratio": round(face_conf, 2),
            "subject_detected_ratio": round(subject_conf, 2),
            "wide_text_ratio": wide_text_ratio,
            "has_burned_in_subtitles": has_burned_subs,
            "burned_in_subtitle_ratio": burned_sub_ratio,
            "ffmpeg_crop_filter": crop_filter,
            "is_center_fallback": subject_conf < 0.20,
            "is_dynamic_pan": is_dynamic_pan,
            "is_multi_subject": is_multi_subj,
            "recommended_layout": "split_screen" if is_multi_subj else ("active_speaker" if subject_conf >= 0.35 else "blur_background"),
            # Clip-relative [start, end) spans of shots with no trackable subject
            # or with wide on-screen text that a 9:16 crop would clip.
            "fit_intervals": fit_intervals,
        }
        if trajectory_dict is not None:
            res["trajectory"] = trajectory_dict
        return res

    def _center_crop_fallback(self, src_w: int, src_h: int, target_aspect_ratio: float) -> Dict[str, Any]:
        crop_h = src_h if src_h % 2 == 0 else src_h - 1
        crop_w = int(crop_h * target_aspect_ratio)
        if crop_w % 2 != 0:
            crop_w -= 1
        crop_w = min(crop_w, src_w)
        center_x = max(0, (src_w - crop_w) // 2)
        if center_x % 2 != 0:
            center_x -= 1

        return {
            "crop_w": crop_w,
            "crop_h": crop_h,
            "crop_x": center_x,
            "crop_y": 0,
            "tracking_confidence": 0.0,
            "face_detected_ratio": 0.0,
            "ffmpeg_crop_filter": f"crop={crop_w}:{crop_h}:{center_x}:0",
            "is_center_fallback": True,
        }


def shot_fit_intervals(
    sample_timestamps: Sequence[float],
    focal_centers: Sequence[Optional[float]],
    scene_cuts: Sequence[float],
    duration_seconds: float,
    min_subject_ratio: float = 0.3,
    min_shot_seconds: float = 0.4,
    wide_text_flags: Optional[Sequence[bool]] = None,
    min_text_ratio: float = 0.25,
) -> List[List[float]]:
    """
    Splits the clip at scene cuts and returns the spans whose shots rarely had a
    face or person in them, OR carried wide on-screen text that a 9:16 crop would
    slice through, merged into [start, end) intervals.

    A shot shorter than ``min_shot_seconds`` keeps the previous shot's layout so
    a one-frame flash does not flip the frame back and forth.
    """
    duration = float(duration_seconds)
    if duration <= 0 or not sample_timestamps:
        return []
    bounds = sorted({0.0, *[float(c) for c in scene_cuts if 0.0 < float(c) < duration]})
    bounds.append(duration)

    ts = list(sample_timestamps)
    text_flags = list(wide_text_flags) if wide_text_flags is not None else None
    shots: List[Tuple[float, float, Optional[bool]]] = []
    j = 0
    for a, b in zip(bounds, bounds[1:]):
        hits = text_hits = total = 0
        while j < len(ts) and ts[j] < b:
            if ts[j] >= a:
                total += 1
                hits += focal_centers[j] is not None
                if text_flags is not None and j < len(text_flags) and text_flags[j]:
                    text_hits += 1
            j += 1
        fit: Optional[bool] = None
        if total > 0 and (b - a) >= min_shot_seconds:
            no_subject = (hits / total) < min_subject_ratio
            has_wide_text = text_flags is not None and (text_hits / total) >= min_text_ratio
            fit = no_subject or has_wide_text
        shots.append((a, b, fit))

    # Undecided (very short or unsampled) shots follow their neighbour.
    decided = [f for _, _, f in shots if f is not None]
    prev = decided[0] if decided else False
    resolved: List[Tuple[float, float, bool]] = []
    for a, b, f in shots:
        prev = prev if f is None else f
        resolved.append((a, b, prev))

    intervals: List[List[float]] = []
    for a, b, f in resolved:
        if not f:
            continue
        if intervals and abs(intervals[-1][1] - a) < 1e-6:
            intervals[-1][1] = b
        else:
            intervals.append([a, b])
    return [[round(a, 3), round(b, 3)] for a, b in intervals]


__all__ = [
    "shot_fit_intervals",
    "FaceFocusedFramer",
    "TrajectoryConfig",
    "KinematicSegment",
    "TrajectoryResult",
    "ConstrainedTrajectoryOptimizer",
    "solveh_banded",
]
