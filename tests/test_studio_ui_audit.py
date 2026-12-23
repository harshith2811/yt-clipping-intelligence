"""
Regression tests for the studio UI audit fixes:

- clips stay visible after the data folder moves (sidecars store absolute paths)
- re-saving a clip updates its sidecar instead of adding a numbered duplicate
- tenant listings never expose raw API keys and need studio auth when it is on
- Settings page values are validated, persisted, and used as render defaults
- a render can target the exact highlight the user picked
"""

import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt_clipping.orchestration.pipeline import _best_window_match
from yt_clipping.orchestration.project_store import ClipSidecarRecord, ProjectStore
from yt_clipping.web import state
from yt_clipping.web.server import app


def _sidecar(store, tmp_path, clip_id="c_move", name="clip_move.mp4"):
    mp4 = tmp_path / "rendered_clips" / name
    mp4.write_bytes(b"x" * 4096)
    store.create_or_get_project("vid_move_1")
    record = ClipSidecarRecord(
        clip_id=clip_id,
        project_id="proj_vid_move_1",
        video_id="vid_move_1",
        file_path=str(mp4),
        relative_url=f"/clips/{name}",
        start_seconds=0.0,
        end_seconds=30.0,
        duration_seconds=30.0,
        score=80.0,
        file_size_bytes=4096,
        status="COMPLETED",
    )
    return record, store.save_clip_sidecar(record)


def _point_sidecars_at_old_location(store):
    """Rewrites every project sidecar as if it was written on another drive."""
    clips_dir = os.path.join(store.projects_dir, os.listdir(store.projects_dir)[0], "clips")
    for name in os.listdir(clips_dir):
        if name.endswith(".json"):
            path = os.path.join(clips_dir, name)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            data["file_path"] = "C:\\Users\\someone\\Downloads\\old-copy\\data\\rendered_clips\\" + os.path.basename(
                data["file_path"]
            )
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
    return clips_dir


def test_clips_survive_moving_the_data_folder(tmp_path):
    store = ProjectStore(base_data_dir=str(tmp_path))
    _sidecar(store, tmp_path)
    clips_dir = _point_sidecars_at_old_location(store)
    # The rendered_clips copy is gone too: only the project copy beside the sidecar remains.
    os.remove(tmp_path / "rendered_clips" / "clip_move.mp4")

    clips = store.list_clips()
    assert [c.clip_id for c in clips] == ["c_move"]
    assert clips[0].status == "COMPLETED"
    assert os.path.dirname(clips[0].file_path) == clips_dir

    # The clip_<id>.json lookup mirror resolves through its sibling sidecar.
    found = store.get_clip_sidecar("c_move")
    assert found is not None and os.path.exists(found.file_path)


def test_resaving_a_clip_updates_its_sidecar_in_place(tmp_path):
    store = ProjectStore(base_data_dir=str(tmp_path))
    record, first_path = _sidecar(store, tmp_path)
    record.caption_package = {"hook_title": "A different hook"}
    second_path = store.save_clip_sidecar(record)

    assert second_path == first_path
    clips_dir = os.path.dirname(first_path)
    descriptive = [n for n in os.listdir(clips_dir) if n.endswith(".json") and not n.startswith("clip_")]
    assert len(descriptive) == 1
    assert store.get_clip_sidecar("c_move").caption_package["hook_title"] == "A different hook"


def test_tenant_listing_hides_raw_keys_and_needs_studio_auth(monkeypatch):
    client = TestClient(app)
    monkeypatch.delenv("WEB_STUDIO_API_KEY", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    body = client.get("/api/v1/external/ai-video/tenants").json()
    assert all("api_key" not in t for t in body["tenants"])

    monkeypatch.setenv("WEB_STUDIO_API_KEY", "studio-key-for-test")
    assert client.get("/api/v1/external/ai-video/tenants").status_code == 401
    assert client.get("/api/v1/external/ai-video/jobs").status_code == 401
    ok = client.get("/api/v1/external/ai-video/tenants", headers={"X-API-Key": "studio-key-for-test"})
    assert ok.status_code == 200
    # Tenant-facing endpoints still skip studio auth and check the tenant's own key instead.
    assert client.get("/api/v1/external/ai-video/status/unknown-job").status_code == 401


@pytest.fixture
def restore_settings(monkeypatch, tmp_path):
    saved = dict(state.STUDIO_SETTINGS)
    monkeypatch.setattr(state, "STUDIO_SETTINGS_PATH", str(tmp_path / "studio_settings.json"))
    yield tmp_path / "studio_settings.json"
    state.STUDIO_SETTINGS.clear()
    state.STUDIO_SETTINGS.update(saved)


def test_settings_are_validated_and_persisted(restore_settings):
    client = TestClient(app)
    assert client.post("/api/v1/settings", json={"subtitle_preset": "cyberpunk"}).status_code == 400
    assert client.post("/api/v1/settings", json={"layout_mode": "sideways"}).status_code == 400
    assert client.post("/api/v1/settings", json={"gpu_acceleration": "yes"}).status_code == 400

    res = client.post(
        "/api/v1/settings",
        json={"subtitle_preset": "neon_cyber", "layout_mode": "blur_background", "gpu_acceleration": False},
    )
    assert res.status_code == 200
    on_disk = json.loads(restore_settings.read_text(encoding="utf-8"))
    assert on_disk["subtitle_preset"] == "neon_cyber"
    assert on_disk["gpu_acceleration"] is False

    # A fresh process picks the saved values up.
    state.STUDIO_SETTINGS["subtitle_preset"] = "hormozi"
    state.load_persisted_studio_settings()
    assert state.STUDIO_SETTINGS["subtitle_preset"] == "neon_cyber"


def test_render_uses_settings_defaults_and_the_picked_window(restore_settings, monkeypatch):
    from yt_clipping.web.routers import video

    state.STUDIO_SETTINGS.update({"layout_mode": "blur_background", "subtitle_preset": "neon_cyber", "gpu_acceleration": False})
    captured = {}

    class FakePipeline:
        def process_video_multi(self, **kwargs):
            captured.update(kwargs)
            return []

    class FakeStore:
        def create_or_get_project(self, *a, **k):
            return SimpleNamespace(project_id="proj_x")

    class FakePolicy:
        def __init__(self, *a, **k):
            pass

        def assert_can_process(self, *a, **k):
            return None

    monkeypatch.setattr(video, "_get_server_attr", lambda name, default: {
        "metadata_service": SimpleNamespace(get_metadata=lambda vid: None),
        "project_store": FakeStore(),
        "LocalRightsPolicy": FakePolicy,
        "build_pipeline": lambda **k: FakePipeline(),
        "validate_rendered_short": lambda *a, **k: {"valid": True},
    }.get(name, default))

    video._render_video_pipeline("vid_x", {"max_clips": 5, "start_seconds": 10.0, "end_seconds": 40.0})
    profile = captured["profile"]
    assert profile.layout_mode == "blur_background"
    assert profile.subtitle_preset == "neon_cyber"
    assert profile.vcodec == "libx264"
    assert captured["candidate_window"] == (10.0, 40.0)
    assert captured["max_clips"] == 1

    # An explicit request value still wins over the Settings default.
    video._render_video_pipeline("vid_x", {"layout": "split_screen"})
    assert captured["profile"].layout_mode == "split_screen"
    assert captured["candidate_window"] is None


def test_render_window_must_be_complete_and_ordered():
    client = TestClient(app)
    assert client.post("/api/v1/render", json={"video_id_or_url": "dQw4w9WgXcQ", "start_seconds": 5}).status_code == 400
    bad = client.post("/api/v1/render", json={"video_id_or_url": "dQw4w9WgXcQ", "start_seconds": 9, "end_seconds": 3})
    assert bad.status_code == 400


def test_best_window_match_picks_the_overlapping_candidate():
    cands = [
        SimpleNamespace(start_seconds=0.0, end_seconds=30.0),
        SimpleNamespace(start_seconds=216.2, end_seconds=257.1),
        SimpleNamespace(start_seconds=240.0, end_seconds=290.0),
    ]
    assert _best_window_match(cands, (216.0, 257.0)) is cands[1]
    with pytest.raises(RuntimeError):
        _best_window_match(cands, (600.0, 640.0))
