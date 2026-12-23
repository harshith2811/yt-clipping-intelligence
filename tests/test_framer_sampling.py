"""
Sampling and detector-chain behaviour of FaceFocusedFramer.

* 23.976/24 fps video used to be analysed every frame because the frame step
  was int(24 / 12) == 1 after rounding down 23.98 / 12.
* With YuNet loaded, the Haar cascade only added false positives at ~100 ms a
  call, so it is skipped.
* Skipped samples reuse the latest detection, misses included, and only real
  hits count toward the face ratio.
"""

import shutil
import subprocess

import numpy as np
import pytest

from yt_clipping.rendering.face_tracker import FaceFocusedFramer

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")


def _make_video(path, seconds=4, fps="24000/1001"):
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=640x360:r={fps}:d={seconds}",
         "-pix_fmt", "yuv420p", str(path)],
        check=True,
        timeout=60,
    )
    return str(path)


class _CountingYuNet:
    def __init__(self, face_every=None):
        self.calls = 0
        self.face_every = face_every

    def setInputSize(self, size):
        self.size = size

    def detect(self, frame):
        self.calls += 1
        if self.face_every and self.calls % self.face_every == 0:
            h, w = frame.shape[:2]
            return None, np.array([[w * 0.6, h * 0.3, h * 0.3, h * 0.3]], dtype=np.float32)
        return None, None


class _CountingCascade:
    def __init__(self):
        self.calls = 0

    def detectMultiScale(self, *args, **kwargs):
        self.calls += 1
        return []


class _CountingSegmenter:
    def __init__(self):
        self.calls = 0

    def detect_subjects(self, frame):
        self.calls += 1
        return []


def _framer(yunet=None):
    framer = FaceFocusedFramer(sample_fps=12.0)
    framer.yunet = yunet
    framer.face_cascade = _CountingCascade()
    framer.subject_segmenter = _CountingSegmenter()
    return framer


def test_ntsc_video_is_sampled_at_the_requested_rate(tmp_path):
    video = _make_video(tmp_path / "ntsc.mp4", seconds=4)
    framer = _framer(_CountingYuNet())
    res = framer.analyze_crop_window(video, start_seconds=0.0, duration_seconds=4.0)
    samples = len(res["trajectory"]["timestamps"])
    assert 46 <= samples <= 50, samples  # ~12/s, not ~24/s
    steps = np.diff(res["trajectory"]["timestamps"])
    assert steps.max() < 0.1


def test_haar_is_skipped_when_yunet_is_loaded(tmp_path):
    video = _make_video(tmp_path / "noface.mp4", seconds=2)
    framer = _framer(_CountingYuNet())
    framer.analyze_crop_window(video, start_seconds=0.0, duration_seconds=2.0)
    assert framer.face_cascade.calls == 0


def test_haar_still_backs_up_a_missing_yunet(tmp_path):
    video = _make_video(tmp_path / "noface.mp4", seconds=2)
    framer = _framer(None)
    framer.analyze_crop_window(video, start_seconds=0.0, duration_seconds=2.0)
    assert framer.face_cascade.calls > 0


def test_misses_are_decimated_and_not_counted(tmp_path):
    video = _make_video(tmp_path / "noface.mp4", seconds=4)
    yunet = _CountingYuNet()
    framer = _framer(yunet)
    res = framer.analyze_crop_window(video, start_seconds=0.0, duration_seconds=4.0)
    samples = len(res["trajectory"]["timestamps"])
    # Alternate samples reuse the last result, so the chain runs about half the time
    # (plus the first sample and any scene cuts on the test pattern).
    assert yunet.calls <= samples // 2 + 4
    assert framer.subject_segmenter.calls == yunet.calls
    assert res["face_detected_ratio"] == 0.0
    assert res["recommended_layout"] == "blur_background"


def test_reused_hits_count_but_stale_hits_do_not(tmp_path):
    video = _make_video(tmp_path / "someface.mp4", seconds=4)
    yunet = _CountingYuNet(face_every=4)  # 1 in 4 real detections finds a face
    framer = _framer(yunet)
    res = framer.analyze_crop_window(video, start_seconds=0.0, duration_seconds=4.0)
    # Each hit also covers the skipped sample after it, so roughly 1/4 of samples.
    assert res["face_detected_ratio"] <= 0.35
