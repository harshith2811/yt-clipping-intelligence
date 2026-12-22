"""Integration fixtures for the cloud control plane.

Tests run against a real PostgreSQL 15 server: either ``YTC_TEST_DATABASE_URL``
or a throwaway ``postgres:15-alpine`` container started through Docker. The
Supabase built-ins are provided by ``supabase_shim.sql`` and the production
migration is applied unmodified through ``cloud_api.migrate``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import asyncpg
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi.testclient import TestClient

from cloud_api.app.config import Settings
from cloud_api.app.main import create_app
from cloud_api.app.storage import SupabaseStorage
from cloud_api.migrate import apply_migrations
from yt_clipping.contracts import pairing_crypto
from yt_clipping.contracts.worker_protocol import (
    HardwareProfile,
    SealedEnvelope,
    VideoEncoder,
    WorkerPairRequest,
)

JWT_SECRET = "test-supabase-jwt-secret-with-at-least-32-chars"
SERVICE_KEY = "test-service-role-key"
ANON_KEY = "test-public-anon-key"
SUPABASE_URL = "http://supabase.test"
SHIM = Path(__file__).with_name("supabase_shim.sql")


# --------------------------------------------------------------------------- database


def _no_database(reason: str) -> None:
    """Skip on a developer machine; in CI a missing database must not look like a pass."""
    if os.environ.get("CI"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def _start_container() -> tuple[str, str]:
    if shutil.which("docker") is None:
        _no_database("docker not available and YTC_TEST_DATABASE_URL not set")
    name = f"ytc-test-pg-{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    try:
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", name, "-e", f"POSTGRES_PASSWORD={password}",
             "-p", "127.0.0.1::5432", "postgres:15-alpine"],
            check=True, capture_output=True, text=True, timeout=120,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        _no_database(f"could not start postgres container: {exc}")
    port = subprocess.run(["docker", "port", name, "5432/tcp"], check=True, capture_output=True, text=True)
    host_port = port.stdout.strip().splitlines()[0].rsplit(":", 1)[1]
    return name, f"postgresql://postgres:{password}@127.0.0.1:{host_port}/postgres"


async def _wait_ready(dsn: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn = await asyncpg.connect(dsn, timeout=3)
            await conn.fetchval("SELECT 1")
            await conn.close()
            return
        except (OSError, asyncpg.PostgresError, asyncio.TimeoutError):
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.5)


async def _bootstrap(dsn: str) -> None:
    await _wait_ready(dsn)
    # The official image restarts once after init; re-check readiness after a beat.
    await asyncio.sleep(1.0)
    await _wait_ready(dsn)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(SHIM.read_text(encoding="utf-8"))
    finally:
        await conn.close()
    await apply_migrations(dsn)


@pytest.fixture(scope="session")
def pg_dsn() -> Any:
    external = os.environ.get("YTC_TEST_DATABASE_URL")
    container: Optional[str] = None
    if external:
        dsn = external
    else:
        container, dsn = _start_container()
    try:
        asyncio.run(_bootstrap(dsn))
        yield dsn
    finally:
        if container:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)


class Db:
    """Synchronous facade over short-lived asyncpg connections for test setup/asserts."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    async def _connect(self) -> asyncpg.Connection:
        conn = await asyncpg.connect(self.dsn)
        for type_name in ("json", "jsonb"):
            await conn.set_type_codec(type_name, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        return conn

    def run(self, fn: Callable[[asyncpg.Connection], Any]) -> Any:
        async def go() -> Any:
            conn = await self._connect()
            try:
                return await fn(conn)
            finally:
                await conn.close()
        return asyncio.run(go())

    def fetch(self, sql: str, *args: Any) -> list[asyncpg.Record]:
        return self.run(lambda c: c.fetch(sql, *args))

    def fetchrow(self, sql: str, *args: Any) -> Optional[asyncpg.Record]:
        return self.run(lambda c: c.fetchrow(sql, *args))

    def fetchval(self, sql: str, *args: Any) -> Any:
        return self.run(lambda c: c.fetchval(sql, *args))

    def execute(self, sql: str, *args: Any) -> str:
        return self.run(lambda c: c.execute(sql, *args))

    def as_role(self, claims: Optional[dict[str, Any]], sql: str, *args: Any, role: str = "authenticated",
                method: str = "fetch") -> Any:
        """Run ``sql`` exactly as PostgREST/Realtime would: SET ROLE + request.jwt.claims."""
        async def go(conn: asyncpg.Connection) -> Any:
            async with conn.transaction():
                await conn.execute("SELECT set_config('request.jwt.claims', $1, true)", json.dumps(claims or {}))
                await conn.execute(f"SET LOCAL ROLE {role}")
                return await getattr(conn, method)(sql, *args)
        return self.run(go)


@pytest.fixture(scope="session")
def db(pg_dsn: str) -> Db:
    return Db(pg_dsn)


# --------------------------------------------------------------------------- world


@dataclass
class World:
    workspace_id: uuid.UUID
    owner_id: uuid.UUID
    admin_id: uuid.UUID
    editor_id: uuid.UUID
    viewer_id: uuid.UUID
    outsider_id: uuid.UUID


def user_claims(user_id: uuid.UUID) -> dict[str, Any]:
    return {"sub": str(user_id), "role": "authenticated", "aud": "authenticated"}


def user_jwt(user_id: uuid.UUID, *, minutes: int = 10, extra: Optional[dict[str, Any]] = None) -> str:
    now = datetime.now(timezone.utc)
    claims = {**user_claims(user_id), "iat": int(now.timestamp()),
              "exp": int((now + timedelta(minutes=minutes)).timestamp()), **(extra or {})}
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256")


def make_world(db: Db, *, daily_job_limit: int = 10, max_devices: int = 5, daily_preview_limit: int = 10) -> World:
    ids = [uuid.uuid4() for _ in range(5)]
    owner, admin, editor, viewer, outsider = ids

    async def seed(conn: asyncpg.Connection) -> uuid.UUID:
        await conn.executemany("INSERT INTO auth.users (id) VALUES ($1)", [(i,) for i in ids])
        ws = await conn.fetchval(
            "INSERT INTO public.workspaces (name, owner_user_id, daily_job_limit, max_devices, daily_preview_limit) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            "Test Studio", owner, daily_job_limit, max_devices, daily_preview_limit,
        )
        await conn.executemany(
            "INSERT INTO public.memberships (workspace_id, user_id, role) VALUES ($1, $2, $3)",
            [(ws, admin, "admin"), (ws, editor, "editor"), (ws, viewer, "viewer")],
        )
        return ws

    ws = db.run(seed)
    return World(ws, owner, admin, editor, viewer, outsider)


@pytest.fixture
def world(db: Db) -> World:
    return make_world(db)


# --------------------------------------------------------------------------- app


@dataclass
class StorageRecorder:
    """Stands in for Supabase Storage at the HTTP boundary."""

    calls: list[httpx.Request] = field(default_factory=list)
    fail: bool = False
    #: object path -> size of the objects that "exist"
    objects: dict[str, int] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.fail:
            return httpx.Response(500, json={"error": "boom"})
        path = request.url.path.split("/storage/v1", 1)[1]
        if path.startswith("/object/info/previews/"):
            size = self.objects.get(path.removeprefix("/object/info/previews/"))
            return httpx.Response(200, json={"size": size}) if size is not None else httpx.Response(404, json={})
        if request.method == "DELETE":
            for name in json.loads(request.content)["prefixes"]:
                self.deleted.append(name)
                self.objects.pop(name, None)
            return httpx.Response(200, json=[])
        if path.startswith("/object/sign/"):
            object_part = path.removeprefix("/object/sign/")
            return httpx.Response(200, json={"signedURL": f"/object/sign/{object_part}?token=signed-read-token"})
        object_part = path.replace("/object/upload/sign/", "", 1)
        return httpx.Response(200, json={"url": f"/object/upload/sign/{object_part}?token=signed-upload-token"})


def make_settings(dsn: str, **overrides: Any) -> Settings:
    base = dict(
        database_url=dsn,
        pairing_pepper=b"test-pairing-pepper-0123456789abcdef",
        public_api_base_url="http://testserver",
        environment="test",
        supabase_url=SUPABASE_URL,
        supabase_service_role_key=SERVICE_KEY,
        supabase_jwt_secret=JWT_SECRET,
        supabase_anon_key=ANON_KEY,
        db_pool_min=1,
        db_pool_max=4,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def storage_recorder() -> StorageRecorder:
    return StorageRecorder()


@pytest.fixture
def app_factory(pg_dsn: str, storage_recorder: StorageRecorder):
    clients: list[TestClient] = []

    def factory(*, storage_enabled: bool = True, **setting_overrides: Any) -> TestClient:
        settings = make_settings(pg_dsn, **setting_overrides)
        storage = (
            SupabaseStorage(SUPABASE_URL, SERVICE_KEY, transport=httpx.MockTransport(storage_recorder.handler))
            if storage_enabled else None
        )
        if not storage_enabled:
            settings = make_settings(pg_dsn, supabase_service_role_key=None, **setting_overrides)
        client = TestClient(create_app(settings, storage=storage))
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(app_factory) -> TestClient:
    return app_factory()


# --------------------------------------------------------------------------- worker simulator


DEFAULT_HARDWARE = HardwareProfile(
    os="Windows 11", cpu="Intel Core i5-10300H", cpu_threads=8, ram_gb=16.0,
    gpu_name="NVIDIA GeForce GTX 1650", vram_mb=4096, cuda_driver="12.4", avx2=True,
    encoder_supported=VideoEncoder.H264_NVENC, free_disk_gb=120.0,
)


@dataclass
class WorkerIdentity:
    identity_key: Ed25519PrivateKey
    box_key: X25519PrivateKey
    hostname: str
    device_id: Optional[uuid.UUID] = None
    workspace_id: Optional[uuid.UUID] = None
    token: Optional[str] = None
    _event_counter: int = 0

    @classmethod
    def generate(cls, hostname: str = "DESKTOP-GTX1650") -> "WorkerIdentity":
        return cls(Ed25519PrivateKey.generate(), X25519PrivateKey.generate(), hostname)

    @property
    def public_key(self) -> str:
        return pairing_crypto.encode_public_key(self.identity_key.public_key())

    @property
    def box_public_key(self) -> str:
        return pairing_crypto.encode_public_key(self.box_key.public_key())

    def pair_request(self, code: str, *, client_time: Optional[datetime] = None,
                     hardware: HardwareProfile = DEFAULT_HARDWARE, tamper: bool = False) -> dict[str, Any]:
        fields = dict(
            pairing_code=code, public_key=self.public_key, box_public_key=self.box_public_key,
            hostname=self.hostname, hardware_profile=hardware, worker_version="3.1.0",
            client_time=client_time or datetime.now(timezone.utc),
        )
        message = WorkerPairRequest.model_construct(**fields, signature="").signing_message()
        if tamper:
            message += b"!"
        signature = pairing_crypto.sign_message(self.identity_key, message)
        return WorkerPairRequest(**fields, signature=signature).model_dump(mode="json")

    def accept(self, response: dict[str, Any]) -> None:
        self.device_id = uuid.UUID(response["device_id"])
        self.workspace_id = uuid.UUID(response["workspace_id"])
        envelope = SealedEnvelope.model_validate(response["sealed_device_token"])
        self.token = pairing_crypto.open_sealed(self.box_key, envelope, self.device_id.bytes).decode("ascii")

    def next_event_id(self) -> str:
        self._event_counter += 1
        return f"evt_{secrets.token_hex(6)}{self._event_counter:04d}"

    def headers(self, idem: Optional[str] = None) -> dict[str, str]:
        return {"X-Worker-Token": self.token or "", "Idempotency-Key": idem or f"idem-{secrets.token_hex(12)}"}

    def sync_body(self, *, events: Optional[list[dict]] = None, leases: Optional[list[dict]] = None,
                  claim: Optional[dict] = None, slots: int = 1, realtime_connected: bool = False,
                  capabilities: Optional[list[str]] = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "protocol_version": 1,
            "device_id": str(self.device_id),
            "capacity": {"heavy_slots_free": slots, "battery_state": "AC_POWER",
                         "network_mode": "unmetered", "free_disk_gb": 48.5},
            "heartbeat": {"worker_version": "3.1.0", "uptime_seconds": 120, "active_job_ids": [],
                          "realtime_connected": realtime_connected},
            "leases": leases or [],
            "events": events or [],
            "claim": claim,
        }
        if capabilities is not None:
            body["capabilities"] = capabilities
        return body

    def progress(self, job_id: Any, fence: int, seq: int, pct: int = 50, stage: str = "TRANSCRIBING") -> dict[str, Any]:
        return {"event_id": self.next_event_id(), "job_id": str(job_id), "fence": fence, "seq": seq,
                "occurred_at": datetime.now(timezone.utc).isoformat(), "type": "STAGE_PROGRESS",
                "stage": stage, "progress_percent": pct, "message": "working"}

    def complete(self, job_id: Any, fence: int, seq: int, type_: str = "JOB_SUCCEEDED", **extra: Any) -> dict[str, Any]:
        body = {"event_id": self.next_event_id(), "job_id": str(job_id), "fence": fence, "seq": seq,
                "occurred_at": datetime.now(timezone.utc).isoformat(), "type": type_}
        body.update(extra)
        return body


def start_pairing(client: TestClient, user_id: uuid.UUID, workspace_id: uuid.UUID) -> str:
    resp = client.post("/api/v1/devices/pair/start", json={"workspace_id": str(workspace_id)},
                       headers={"Authorization": f"Bearer {user_jwt(user_id)}"})
    assert resp.status_code == 201, resp.text
    return resp.json()["pairing_code"]


def pair_worker(client: TestClient, world: World, hostname: str = "DESKTOP-GTX1650") -> WorkerIdentity:
    worker = WorkerIdentity.generate(hostname)
    code = start_pairing(client, world.owner_id, world.workspace_id)
    resp = client.post("/api/v1/worker/pair", json=worker.pair_request(code))
    assert resp.status_code == 201, resp.text
    worker.accept(resp.json())
    return worker


def enqueue_job(db: Db, world: World, *, as_user: Optional[uuid.UUID] = None, job_type: str = "RENDER",
                priority: int = 5, device_id: Optional[uuid.UUID] = None, max_attempts: int = 3,
                payload: Optional[dict] = None) -> uuid.UUID:
    """Insert a job the way the web studio does: through RLS as an editor."""
    return db.as_role(
        user_claims(as_user or world.editor_id),
        "INSERT INTO public.jobs (workspace_id, device_id, job_type, priority, payload, max_attempts) "
        "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        world.workspace_id, device_id, job_type, priority,
        payload if payload is not None else {"video_id": "dQw4w9WgXcQ"}, max_attempts,
        method="fetchval",
    )


def do_sync(client: TestClient, worker: WorkerIdentity, body: dict[str, Any], idem: Optional[str] = None):
    return client.post("/api/v1/worker/sync", json=body, headers=worker.headers(idem))


def claim_one(client: TestClient, worker: WorkerIdentity, **kw: Any) -> dict[str, Any]:
    resp = do_sync(client, worker, worker.sync_body(claim={"max_jobs": 1}, **kw))
    assert resp.status_code == 200, resp.text
    jobs = resp.json()["claimed_jobs"]
    assert len(jobs) == 1, resp.json()
    return jobs[0]
