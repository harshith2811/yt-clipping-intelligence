"""The Studio review queue: list intents, watch a preview, approve, reject, resolve."""

from __future__ import annotations

import uuid

from ytc_cloud_testkit import enqueue_job, make_world, user_jwt

CLIP = "dQw4w9WgXcQ_c1"
SHA = "a" * 64
ART = {"clip_id": CLIP, "sha256": SHA, "duration_s": 31.5, "width": 1080, "height": 1920, "byte_size": 5000}


def auth(user):
    return {"Authorization": f"Bearer {user_jwt(user)}"}


def rendered(db, world, clip=CLIP, artifact=None):
    job = enqueue_job(db, world)
    db.execute("UPDATE public.jobs SET state='SUCCEEDED', result=$2 WHERE id=$1", job,
               {"artifacts": [artifact or {**ART, "clip_id": clip}]})
    return job


def intent(client, world, user=None, clip=CLIP, **kw):
    resp = client.post(f"/api/v1/clips/{clip}/intents", headers=auth(user or world.editor_id), json={
        "workspace_id": str(world.workspace_id), "platform": "youtube", "destination_ref": "default",
        "metadata": {"title": "Best moment", "description": "Watch"}, **kw})
    assert resp.status_code == 201, resp.text
    return resp.json()


def queue(client, user, **params):
    resp = client.get("/api/v1/clips/intents", headers=auth(user), params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def add_preview(db, world, job, clip=CLIP, kind="video", status="UPLOADED", path=None):
    content_type, size, duration = ("video/mp4", 2000, 30.0) if kind == "video" else ("image/webp", 900, None)
    db.execute(
        "INSERT INTO public.previews (workspace_id, job_id, clip_id, kind, object_path, content_type, byte_size, "
        "width, height, duration_s, sha256, status) VALUES ($1,$2,$3,$4,$5,$6,$7,720,1280,$8,$9,$10)",
        world.workspace_id, job, clip, kind, path or f"{world.workspace_id}/{uuid.uuid4().hex}.{kind}",
        content_type, size, duration, "b" * 64, status)


# ------------------------------------------------------------------ listing


def test_queue_shows_what_a_reviewer_must_approve(client, db, world):
    rendered(db, world)
    created = intent(client, world)
    [item] = queue(client, world.viewer_id)

    assert item["intent_id"] == created["intent_id"]
    assert item["state"] == "REVIEW_REQUIRED"
    assert item["metadata"] == {"title": "Best moment", "description": "Watch"}
    assert item["metadata_hash"] == created["metadata_hash"]
    assert item["artifacts"] == [{k: ART[k] for k in ("sha256", "duration_s", "width", "height", "byte_size")}]
    assert item["can_edit"] is False and item["has_preview"] is False


def test_approving_with_what_the_queue_shows_succeeds(client, db, world):
    rendered(db, world)
    intent(client, world)
    [item] = queue(client, world.editor_id)
    resp = client.post(f"/api/v1/clips/{CLIP}/approve", headers=auth(world.editor_id), json={
        "intent_id": item["intent_id"], "artifact_sha256": item["artifacts"][0]["sha256"],
        "metadata_hash": item["metadata_hash"]})
    assert resp.status_code == 200, resp.text
    [after] = queue(client, world.editor_id)
    assert after["state"] == "APPROVED" and after["approved_sha256"] == SHA
    assert after["approved_by"] == str(world.editor_id)


def test_queue_never_shows_another_workspace(client, db, world):
    other = make_world(db)
    rendered(db, other)
    intent(client, other, other.editor_id)
    assert queue(client, world.owner_id) == []
    assert queue(client, world.outsider_id) == []
    assert queue(client, world.owner_id, workspace_id=str(other.workspace_id)) == []


def test_items_needing_a_human_come_first_and_filters_work(client, db, world):
    rendered(db, world, clip="aaaaaaaaaaa_c1")
    rendered(db, world, clip="bbbbbbbbbbb_c2")
    first = intent(client, world, clip="aaaaaaaaaaa_c1")
    second = intent(client, world, clip="bbbbbbbbbbb_c2")
    client.post("/api/v1/clips/bbbbbbbbbbb_c2/cancel", headers=auth(world.editor_id),
                json={"intent_id": second["intent_id"]})

    ordered = queue(client, world.editor_id)
    assert [i["intent_id"] for i in ordered] == [first["intent_id"], second["intent_id"]]
    assert [i["state"] for i in queue(client, world.editor_id, state="CANCELED")] == ["CANCELED"]


def test_bad_queue_parameters_are_refused(client, world):
    h = auth(world.editor_id)
    assert client.get("/api/v1/clips/intents", headers=h, params={"state": "NOPE"}).status_code == 422
    assert client.get("/api/v1/clips/intents", headers=h, params={"workspace_id": "x"}).status_code == 422
    assert client.get("/api/v1/clips/intents", headers=h, params={"limit": "lots"}).status_code == 422
    assert client.get("/api/v1/clips/intents").status_code == 401


# ------------------------------------------------------------------ rejecting


def test_editors_can_reject_before_publishing(client, db, world):
    rendered(db, world)
    data = intent(client, world)
    body = {"intent_id": data["intent_id"]}
    assert client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.viewer_id), json=body).status_code == 403
    assert client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.outsider_id), json=body).status_code == 404
    resp = client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.editor_id), json=body)
    assert resp.status_code == 200 and resp.json()["state"] == "CANCELED"
    assert client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.editor_id), json=body).status_code == 409
    events = [r["event_type"] for r in db.fetch(
        "SELECT event_type FROM public.audit_events WHERE workspace_id=$1 ORDER BY seq", world.workspace_id)]
    assert events == ["PUBLISH_INTENT_CREATED", "PUBLISH_INTENT_CANCELED"]
    intent(client, world)  # the destination is free again


def test_publishing_cannot_be_rejected(client, db, world):
    rendered(db, world)
    data = intent(client, world)
    client.post(f"/api/v1/clips/{CLIP}/approve", headers=auth(world.editor_id), json={
        "intent_id": data["intent_id"], "artifact_sha256": SHA, "metadata_hash": data["metadata_hash"]})
    db.execute("UPDATE public.publish_intents SET state='PUBLISHING' WHERE id=$1", uuid.UUID(data["intent_id"]))
    resp = client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.editor_id), json={"intent_id": data["intent_id"]})
    assert resp.status_code == 409


# ------------------------------------------------------------------ previews


def test_preview_is_signed_for_members_only(client, db, world, storage_recorder):
    job = rendered(db, world)
    intent(client, world)
    add_preview(db, world, job, path=f"{world.workspace_id}/old.mp4")
    add_preview(db, world, job, kind="poster")
    [item] = queue(client, world.viewer_id)
    assert item["has_preview"] is True

    params = {"workspace_id": str(world.workspace_id)}
    resp = client.get(f"/api/v1/clips/{CLIP}/preview", headers=auth(world.viewer_id), params=params)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "signed-read-token" in body["video"]["url"] and "signed-read-token" in body["poster"]["url"]
    assert body["video"]["duration_s"] == 30.0 and body["poster"]["duration_s"] is None
    assert resp.headers["cache-control"] == "no-store"

    assert client.get(f"/api/v1/clips/{CLIP}/preview", headers=auth(world.outsider_id),
                      params=params).status_code == 404
    assert client.get(f"/api/v1/clips/{CLIP}/preview", headers=auth(world.viewer_id)).status_code == 422


def test_expired_or_unuploaded_previews_are_not_offered(client, db, world):
    job = rendered(db, world)
    intent(client, world)
    add_preview(db, world, job, status="GRANTED")
    add_preview(db, world, job, status="DELETED")
    [item] = queue(client, world.viewer_id)
    assert item["has_preview"] is False
    resp = client.get(f"/api/v1/clips/{CLIP}/preview", headers=auth(world.viewer_id),
                      params={"workspace_id": str(world.workspace_id)})
    assert resp.status_code == 404


def test_storage_outage_is_reported_not_hidden(client, db, world, storage_recorder):
    job = rendered(db, world)
    add_preview(db, world, job)
    storage_recorder.fail = True
    resp = client.get(f"/api/v1/clips/{CLIP}/preview", headers=auth(world.viewer_id),
                      params={"workspace_id": str(world.workspace_id)})
    assert resp.status_code == 503 and "token" not in resp.text


# ------------------------------------------------------------------ rendered clips


def clips(client, user, world, **params):
    return client.get("/api/v1/clips", headers=auth(user), params={"workspace_id": str(world.workspace_id), **params})


def test_rendered_clips_are_listed_with_their_live_intents(client, db, world):
    job = rendered(db, world)
    rendered(db, world, clip="kJQP7kiw5Fk_c2")
    add_preview(db, world, job)
    intent(client, world)
    resp = clips(client, world.viewer_id, world)
    assert resp.status_code == 200, resp.text
    by_clip = {c["clip_id"]: c for c in resp.json()}
    assert set(by_clip) == {CLIP, "kJQP7kiw5Fk_c2"}
    mine = by_clip[CLIP]
    assert (mine["sha256"], mine["width"], mine["height"], mine["has_preview"]) == (SHA, 1080, 1920, True)
    assert mine["live_intents"] == [{"platform": "youtube", "destination_ref": "default", "state": "REVIEW_REQUIRED"}]
    assert by_clip["kJQP7kiw5Fk_c2"]["live_intents"] == [] and by_clip["kJQP7kiw5Fk_c2"]["has_preview"] is False


def test_rendered_clips_hide_unfinished_jobs_and_other_workspaces(client, db, world):
    job = enqueue_job(db, world)
    db.execute("UPDATE public.jobs SET state='FAILED', result=$2 WHERE id=$1", job, {"artifacts": [ART]})
    other = make_world(db)
    rendered(db, other)
    assert clips(client, world.owner_id, world).json() == []
    assert clips(client, world.outsider_id, world).status_code == 404
    assert client.get("/api/v1/clips", headers=auth(world.owner_id)).status_code == 422


def test_canceled_intents_do_not_count_as_live(client, db, world):
    rendered(db, world)
    data = intent(client, world)
    client.post(f"/api/v1/clips/{CLIP}/cancel", headers=auth(world.editor_id), json={"intent_id": data["intent_id"]})
    [clip] = clips(client, world.editor_id, world).json()
    assert clip["live_intents"] == []
