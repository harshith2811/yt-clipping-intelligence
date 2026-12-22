"""YuNet Face Detection Module using OpenCV FaceDetectorYN."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from ytc_edge.files import sha256_file

logger = logging.getLogger("ytc.vision.yunet")

FaceBox = Tuple[float, float, float, float, float]  # (x, y, w, h, score)


#: opencv_zoo face_detection_yunet_2023mar.onnx
YUNET_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"


def _data_dir() -> Path:
    if sys.platform == "win32":
        return Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "YTClipper" / "models"
    return Path.home() / ".config" / "ytclipper" / "models"


def find_yunet_model() -> Optional[Path]:
    """Find face_detection_yunet_2023mar.onnx in common workspace locations."""
    candidates = [
        Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx",  # shipped in the wheel
        _data_dir() / "face_detection_yunet_2023mar.onnx",
    ]
    for c in candidates:
        if c.is_file():
            if sha256_file(c) == YUNET_SHA256:
                return c.resolve()
            logger.warning("ignoring %s: checksum does not match the pinned YuNet weights", c)
    return None


class YuNetFaceDetector:
    """Fast, accurate face detector using OpenCV FaceDetectorYN ONNX model."""

    def __init__(
        self,
        model_path: Optional[Path | str] = None,
        score_threshold: float = 0.6,
        nms_threshold: float = 0.3,
        top_k: int = 20,
        max_input_width: int = 960,
    ) -> None:
        import cv2

        resolved_path = Path(model_path) if model_path else find_yunet_model()
        if not resolved_path or not resolved_path.is_file():
            raise FileNotFoundError(f"YuNet ONNX model not found: {resolved_path}")

        self._detector = cv2.FaceDetectorYN.create(
            str(resolved_path), "", (320, 320), score_threshold, nms_threshold, top_k
        )
        self._input_size: Optional[Tuple[int, int]] = None
        self._max_input_width = max(64, int(max_input_width))

    def detect(self, frame_bgr) -> List[FaceBox]:
        """Detect faces in BGR frame; returns [(x, y, w, h, score)]."""
        import cv2
        import numpy as np

        height, width = frame_bgr.shape[:2]
        if width <= 0 or height <= 0:
            return []

        scale = 1.0
        image = frame_bgr
        if width > self._max_input_width:
            scale = self._max_input_width / float(width)
            image = cv2.resize(
                frame_bgr,
                (self._max_input_width, max(1, int(round(height * scale)))),
                interpolation=cv2.INTER_AREA,
            )

        if image.ndim == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)

        size = (image.shape[1], image.shape[0])
        if size != self._input_size:
            self._detector.setInputSize(size)
            self._input_size = size

        _, faces = self._detector.detect(np.ascontiguousarray(image))
        if faces is None:
            return []

        boxes: List[FaceBox] = []
        for face in faces:
            x, y, w, h = (float(v) / scale for v in face[:4])
            score = float(face[-1])
            x0, y0 = max(0.0, x), max(0.0, y)
            x1, y1 = min(float(width), x + w), min(float(height), y + h)
            if x1 - x0 > 2 and y1 - y0 > 2:
                boxes.append((x0, y0, x1 - x0, y1 - y0, score))
        return boxes
