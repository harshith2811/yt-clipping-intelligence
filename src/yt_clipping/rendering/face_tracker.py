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
    ):
        self.sample_fps = max(1.0, float(sample_fps))
        self.ema_alpha = ema_alpha
        self.scene_jump_threshold = scene_jump_threshold
        self.smoothing_mode = smoothing_mode.lower()
        self.max_pan_velocity = max_pan_velocity
        self.max_pan_acceleration = max_pan_acceleration
        self.deadband_px = deadband_px
        self.min_face_ratio = min_face_ratio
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
        start_frame = int(start_seconds * fps)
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

        # Shot boundary tracking via histogram correlation
        prev_hist = None
        scene_cuts: List[float] = [0.0]

        # Keyframe decimation optimization for high sample rates (> 6.0 FPS)
        last_known_focal_x: Optional[float] = None
        has_previous_result = False
        decimate_step = 2 if self.sample_fps > 6.0 else 1

        for i in range(total_frames):
            t_rel = float(i) / fps
            if t_rel + 1e-6 < next_sample_t:
                # Accelerated sampling: skip pixel decoding for unneeded intermediate frames
                if not cap.grab():
                    break
                continue
            next_sample_t += sample_interval
            if next_sample_t <= t_rel:
                next_sample_t = t_rel + sample_interval

            ret, frame = cap.read()
            if not ret or frame is None:
                break

            num_samples += 1
            sample_timestamps.append(t_rel)

            # Scene jump detection via 32-bin HSV color histogram correlation
            hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
            hist = cv2.calcHist([hsv], [0, 1], None, [32, 32], [0, 180, 0, 256])
            cv2.normalize(hist, hist, alpha=0, beta=1, norm_type=cv2.NORM_MINMAX)

            is_scene_cut = False
            if prev_hist is not None:
                sim = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL)
                if sim < 0.45:  # Significant visual shift indicates camera/scene cut
                    scene_cuts.append(t_rel)
                    is_scene_cut = True
            prev_hist = hist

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
                                if len(valid_faces) >= 2:
                                    fxs = sorted([f[0] + f[2] / 2.0 for f in valid_faces])
                                    if (fxs[-1] - fxs[0]) > (crop_w * 0.75):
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
                            if len(subjects) >= 2:
                                xs = sorted([s["center_x"] for s in subjects])
                                if (xs[-1] - xs[0]) > (crop_w * 0.80):
                                    multi_subject_count += 1
                            best_subj = max(subjects, key=lambda s: s["width"] * s["height"])
                            focal_x = int(best_subj["center_x"])
                    except Exception:
                        pass

                last_known_focal_x = focal_x
                has_previous_result = True

            raw_focal_centers.append(focal_x)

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

        res: Dict[str, Any] = {
            "crop_w": crop_w,
            "crop_h": crop_h,
            "crop_x": median_x,
            "crop_y": 0,
            "tracking_confidence": round(subject_conf, 2),
            "face_detected_ratio": round(face_conf, 2),
            "subject_detected_ratio": round(subject_conf, 2),
            "ffmpeg_crop_filter": crop_filter,
            "is_center_fallback": subject_conf < 0.20,
            "is_dynamic_pan": is_dynamic_pan,
            "is_multi_subject": is_multi_subj,
            "recommended_layout": "split_screen" if is_multi_subj else ("active_speaker" if subject_conf >= 0.35 else "blur_background"),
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


__all__ = [
    "FaceFocusedFramer",
    "TrajectoryConfig",
    "KinematicSegment",
    "TrajectoryResult",
    "ConstrainedTrajectoryOptimizer",
    "solveh_banded",
]
