"""The opening of a video is always the most replayed point; real peaks must still be found."""

import json

from src.yt_clipping.contracts.models import HeatmapPoint
from src.yt_clipping.discovery.heatmap import HeatmapAnalyzer


def _curve(values, step=15.0):
    return [HeatmapPoint(start_time=i * step, end_time=(i + 1) * step, value=v) for i, v in enumerate(values)]


def _long_video_curve():
    # 100 points: 1.0 at the start (everyone is still watching), a low body around
    # 0.12, and one real replay peak of 0.48 at point 50 -- like a 25-minute video.
    values = [1.0, 0.3, 0.2] + [0.12] * 97
    values[49], values[50], values[51] = 0.3, 0.48, 0.3
    return _curve(values)


def test_body_peak_is_found_despite_the_opening_spike():
    peaks = HeatmapAnalyzer().detect_peaks(_long_video_curve(), total_duration=1500.0)
    assert peaks, "the 0.48 replay peak was lost under the opening's 1.0"
    top = peaks[0]
    assert 740 <= top.center_time <= 780
    assert top.classification == "GLOBAL_MAXIMA"


def test_cached_heatmap_peaks_are_recomputed(tmp_path):
    # A cache written by an older detector holds no peaks; reading it must not keep that.
    points = _long_video_curve()
    (tmp_path / "vid.json").write_text(json.dumps({
        "video_id": "vid", "source": "YOUTUBE_HEATMAP",
        "points": [p.to_dict() if hasattr(p, "to_dict") else p.__dict__ for p in points],
        "peaks": [], "global_peak": None,
    }), encoding="utf-8")
    data = HeatmapAnalyzer(cache_dir=str(tmp_path)).extract_heatmap("vid", duration_seconds=1500.0)
    assert data.peaks and data.global_peak is not None
