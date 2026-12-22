"""Tests for capability-based routing, JobSpec validation, job creation, and preview completion."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ytc_protocol.job_spec import JobSpec, StepSpec, SourceSpec
from ytc_cloud_testkit import (
    claim_one,
    do_sync,
    enqueue_job,
    pair_worker,
    user_jwt,
)


def test_job_spec_dag_cycle_detection():
    # Valid linear DAG
    spec = JobSpec(
        source=SourceSpec(kind="url", uri="https://example.com/video.mp4"),
        steps=[
            StepSpec(id="step1", capability="media.probe", inputs={}),
            StepSpec(id="step2", capability="render.h264.libx264", inputs={}, depends_on=["step1"]),
        ],
    )
    assert len(spec.steps) == 2

    # Cycle detection
    with pytest.raises(ValidationError, match="Cycle detected"):
        JobSpec(
            source=SourceSpec(kind="url", uri="https://example.com/video.mp4"),
            steps=[
                StepSpec(id="step1", capability="render.h264.libx264", depends_on=["step2"]),
                StepSpec(id="step2", capability="render.h264.libx264", depends_on=["step1"]),
            ],
        )

    # Self-dependency
    with pytest.raises(ValidationError, match="cannot depend on itself"):
        JobSpec(
            source=SourceSpec(kind="url", uri="https://example.com/video.mp4"),
            steps=[
                StepSpec(id="step1", capability="render.h264.libx264", depends_on=["step1"]),
            ],
        )

    # Unknown dependency
    with pytest.raises(ValidationError, match="unknown step"):
        JobSpec(
            source=SourceSpec(kind="url", uri="https://example.com/video.mp4"),
            steps=[
                StepSpec(id="step1", capability="render.h264.libx264", depends_on=["ghost"]),
            ],
        )


def test_capability_based_routing(client, db, world):
    """An NVENC-only job is never leased to a CPU-only device."""
    worker_cpu = pair_worker(client, world, "NODE-CPU")
    worker_gpu = pair_worker(client, world, "NODE-GPU")

    # Sync capabilities
    do_sync(client, worker_cpu, worker_cpu.sync_body(capabilities=["render.h264.libx264", "asr.whisper.cpu"]))
    do_sync(client, worker_gpu, worker_gpu.sync_body(capabilities=["render.h264.nvenc", "render.h264.libx264", "asr.whisper.cuda"]))

    # Enqueue an NVENC-requiring job
    job_id = db.fetchval(
        """
        INSERT INTO public.jobs
            (workspace_id, job_type, priority, payload, required_capabilities)
        VALUES ($1, 'CUSTOM', 5, '{"test": 1}', ARRAY['render.h264.nvenc'])
        RETURNING id
        """,
        world.workspace_id,
    )

    # CPU worker tries to claim -> gets None
    resp_cpu = do_sync(client, worker_cpu, worker_cpu.sync_body(claim={"max_jobs": 1}))
    assert resp_cpu.json()["claimed_jobs"] == []

    # GPU worker tries to claim -> succeeds
    resp_gpu = do_sync(client, worker_gpu, worker_gpu.sync_body(claim={"max_jobs": 1}))
    claimed = resp_gpu.json()["claimed_jobs"]
    assert len(claimed) == 1
    assert claimed[0]["job_id"] == str(job_id)
    assert claimed[0]["required_capabilities"] == ["render.h264.nvenc"]


def test_cloud_jobs_api_and_job_spec_validation(client, db, world):
    """POST /api/v1/jobs requires editor+ role and validates JobSpec."""
    headers = {"Authorization": f"Bearer {user_jwt(world.editor_id)}"}
    valid_payload = {
        "spec_version": 1,
        "source": {"kind": "url", "uri": "https://example.com/video.mp4"},
        "steps": [
            {"id": "download", "capability": "media.probe", "inputs": {}},
        ],
        "outputs": {"clip_naming_base": "{video_id}"},
    }

    # Successful creation
    resp = client.post(
        "/api/v1/jobs",
        json={
            "workspace_id": str(world.workspace_id),
            "job_type": "CUSTOM",
            "priority": 7,
            "required_capabilities": ["render.h264.libx264"],
            "payload": valid_payload,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    job_data = resp.json()
    assert "job_id" in job_data
    assert job_data["state"] == "QUEUED"

    # Viewer role forbidden
    viewer_headers = {"Authorization": f"Bearer {user_jwt(world.viewer_id)}"}
    resp_viewer = client.post(
        "/api/v1/jobs",
        json={
            "workspace_id": str(world.workspace_id),
            "job_type": "CUSTOM",
            "priority": 5,
            "payload": valid_payload,
        },
        headers=viewer_headers,
    )
    assert resp_viewer.status_code == 403


def test_preview_complete_endpoint(client, db, world, storage_recorder):
    """Worker can complete a preview after uploading it."""
    worker = pair_worker(client, world)
    job_id = enqueue_job(db, world, payload={"video_id": "test_v", "clips": [[0, 10]]})
    claimed = claim_one(client, worker)
    fence = claimed["fence"]

    # Request grant
    grant_resp = client.post(
        "/api/v1/worker/preview-grant",
        json={
            "job_id": str(job_id),
            "fence": fence,
            "clip_id": "test_v_c1",
            "kind": "video",
            "content_type": "video/mp4",
            "byte_size": 1024,
            "width": 720,
            "height": 1280,
            "duration_s": 10.0,
            "sha256": "a" * 64,
        },
        headers={
            "X-Worker-Token": worker.token,
            "Idempotency-Key": "idemp-grant-11111111",
        },
    )
    assert grant_resp.status_code == 201, grant_resp.text

    storage_recorder.objects[grant_resp.json()["object_path"]] = 1024

    # Complete preview
    comp_resp = client.post(
        "/api/v1/worker/preview-complete",
        json={
            "job_id": str(job_id),
            "fence": fence,
            "clip_id": "test_v_c1",
            "kind": "video",
            "sha256": "a" * 64,
            "byte_size": 1024,
        },
        headers={"X-Worker-Token": worker.token},
    )
    assert comp_resp.status_code == 200, comp_resp.text
    assert comp_resp.json()["status"] == "UPLOADED"
