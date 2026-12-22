"""Vision and Face Detection Backend."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Type

from pydantic import BaseModel
from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_edge.files import validate_safe_name
from ytc_edge.procs import ProcessCancelled
from ytc_protocol.job_spec import StepSpec
from .reframe import compute_smart_crop_9x16
from .yunet import YuNetFaceDetector, find_yunet_model

logger = logging.getLogger("ytc.backends.vision")


class VisionBackend(Backend):
    """Vision processing backend for YuNet face tracking and 9:16 reframing."""

    def __init__(self, name: str = "vision") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        if importlib.util.find_spec("cv2") is None:
            return ProbeResult(
                name=self.name,
                available=False,
                capabilities=[],
                details={"reason": "OpenCV (cv2) is not installed"},
            )

        model_path = find_yunet_model()
        if not model_path:
            return ProbeResult(
                name=self.name,
                available=False,
                capabilities=[],
                details={"reason": "YuNet ONNX model not found"},
            )

        return ProbeResult(
            name=self.name,
            available=True,
            capabilities=["vision.face.yunet", "vision.reframe.9x16"],
            details={"model": model_path.name},
        )

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        cap = step.capability
        if cap == "vision.face.yunet":
            return await self._execute_face_detection(step, ctx)
        elif cap == "vision.reframe.9x16":
            return await self._execute_reframe(step, ctx)
        return StepResult(step_id=step.id, status="failed", error=f"Unsupported capability: {cap}")

    async def _execute_face_detection(self, step: StepSpec, ctx: StepContext) -> StepResult:
        source = ctx.resolve_input(step.inputs.get("video_path") or step.inputs.get("source_path"))
        name = validate_safe_name(step.inputs.get("output_json", "faces.json"))
        # Minutes of CPU work: on the event loop it would starve lease renewals.
        payload = await asyncio.to_thread(self._detect, source, ctx)
        ctx.artifacts.open_part(name).write_text(json.dumps(payload), encoding="utf-8")
        info = await ctx.promote(name)
        return StepResult(step.id, "completed", {
            "faces_json": str(info.path), "detections_count": len(payload["detections"]),
            "width": payload["video_width"], "height": payload["video_height"]})

    @staticmethod
    def _detect(source: Path, ctx: StepContext) -> Dict[str, Any]:
        import cv2

        detector = YuNetFaceDetector()
        deadline = time.monotonic() + ctx.step_timeout_s  # a thread cannot be cancelled from outside
        capture = cv2.VideoCapture(str(source))
        if not capture.isOpened():
            raise ValueError("could not open video file")
        try:
            fps = capture.get(cv2.CAP_PROP_FPS) or 30.0
            total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
            stride = max(1, int(fps * 0.25))
            detections: List[Dict[str, Any]] = []
            last_report, index = 0.0, 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("face detection exceeded the step deadline")
                if ctx.cancelled.is_set():
                    raise ProcessCancelled("cancelled during face detection")
                if index % stride:
                    if not capture.grab():  # skip decoding frames that are not analysed
                        break
                else:
                    ok, frame = capture.read()
                    if not ok:
                        break
                    detections.append({"t": round(index / fps, 3), "frame": index, "faces": [
                        {"box": [round(v, 2) for v in b[:4]], "score": round(b[4], 3)} for b in detector.detect(frame)]})
                    if time.monotonic() - last_report > 2.0:
                        last_report = time.monotonic()
                        ctx.progress(min(99, int(index / total * 100)), f"Face tracking frame {index}/{total}")
                index += 1
            return {"video_width": int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)),
                    "video_height": int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT)), "fps": fps, "detections": detections}
        finally:
            capture.release()

    async def _execute_reframe(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = step.inputs
        detections: List[Dict[str, Any]] = []
        width, height = inputs.get("width") or inputs.get("video_width"), inputs.get("height") or inputs.get("video_height")
        if inputs.get("faces_json"):
            data = json.loads(ctx.resolve_input(inputs["faces_json"]).read_text(encoding="utf-8"))
            detections, width, height = data["detections"], data["video_width"], data["video_height"]
        if not width or not height:
            raise ValueError("reframing needs faces_json or explicit width and height")
        start = float(inputs.get("start_s") or 0.0)
        crop = compute_smart_crop_9x16(int(width), int(height), detections, start_s=start)
        name = validate_safe_name(inputs.get("output_json", "reframe.json"))
        ctx.artifacts.open_part(name).write_text(json.dumps(crop), encoding="utf-8")
        info = await ctx.promote(name)
        return StepResult(step.id, "completed", {
            "reframe_json": str(info.path), "crop_filter": crop["filter"],
            **{key: crop[key] for key in ("crop_w", "crop_h", "crop_x", "crop_y")}})
