"""SQLite WAL Edge State Persistence (Architecture V3.1, Doc 04).

Guarantees 100% offline autonomy and telemetry durability. Progress checkpoints
and outbox events are committed within the same atomic transaction.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import TypeAdapter, ValidationError

from ytc_protocol.worker_protocol import WorkerEvent

logger = logging.getLogger("ytc.edge.db")

MAX_MESSAGE_CHARS = 280


WORKER_EVENT_ADAPTER: TypeAdapter[Any] = TypeAdapter(WorkerEvent)


class PublishStateConflict(RuntimeError):
    """A publish intent is in a state from which a new attempt could duplicate a post."""

    def __init__(self, intent_id: str, state: str) -> None:
        super().__init__(f"publish intent {intent_id} is {state}; a new attempt is not allowed")
        self.intent_id = intent_id
        self.state = state


def get_default_db_path() -> Path:
    import os
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / "YTClipper" / "data" / "edge.db"
    return Path.home() / ".config" / "ytclipper" / "edge.db"


class EdgeDatabase:
    """Thread-safe SQLite database manager for local edge state."""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.path = Path(db_path) if db_path is not None else get_default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One short-lived connection: commits on success, rolls back on error, always closes."""
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS local_outbox (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    fence INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    acked_at TEXT,
                    quarantined_at TEXT,
                    quarantine_reason TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    delivery_status TEXT NOT NULL DEFAULT 'PENDING',
                    idempotency_key TEXT,
                    serialized_request_body TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_unacked ON local_outbox(acked_at) WHERE acked_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_outbox_quarantine ON local_outbox(quarantined_at);

                CREATE TABLE IF NOT EXISTS stage_checkpoints (
                    job_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    checkpoint_data TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, stage)
                );

                CREATE TABLE IF NOT EXISTS jobs_local (
                    job_id TEXT PRIMARY KEY,
                    fence INTEGER NOT NULL,
                    spec_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_event_seq INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS artifacts (
                    clip_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    path TEXT NOT NULL,
                    duration_s REAL,
                    width INTEGER,
                    height INTEGER,
                    byte_size INTEGER,
                    verified_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, clip_id)
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts(job_id);

                CREATE TABLE IF NOT EXISTS quota_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_quota_date ON quota_ledger(platform, recorded_at);

                CREATE TABLE IF NOT EXISTS publish_intents_local (
                    intent_id TEXT PRIMARY KEY,
                    clip_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    state TEXT NOT NULL,
                    artifact_sha256 TEXT NOT NULL,
                    metadata_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );

                -- The exact bytes of an unanswered sync survive a restart, so its
                -- Idempotency-Key always replays the identical request.
                CREATE TABLE IF NOT EXISTS pending_sync (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    idempotency_key TEXT NOT NULL,
                    body BLOB NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            # Seamless column additions for pre-existing local databases
            for col_sql in (
                "ALTER TABLE local_outbox ADD COLUMN quarantined_at TEXT",
                "ALTER TABLE local_outbox ADD COLUMN quarantine_reason TEXT",
                "ALTER TABLE local_outbox ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE local_outbox ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'PENDING'",
                "ALTER TABLE local_outbox ADD COLUMN idempotency_key TEXT",
                "ALTER TABLE local_outbox ADD COLUMN serialized_request_body TEXT",
                "ALTER TABLE jobs_local ADD COLUMN last_event_seq INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE publish_intents_local ADD COLUMN detail_json TEXT NOT NULL DEFAULT '{}'",
            ):
                try:
                    conn.execute(col_sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):
                        raise
            self._migrate_artifacts_key(conn)

    @staticmethod
    def _migrate_artifacts_key(conn: sqlite3.Connection) -> None:
        """Early databases keyed artifacts by clip_id alone; SQLite can only change that by rebuilding."""
        key = [r["name"] for r in sorted(conn.execute("PRAGMA table_info(artifacts)"), key=lambda r: r["pk"]) if r["pk"]]
        if key == ["job_id", "clip_id"]:
            return
        columns = "clip_id, job_id, sha256, path, duration_s, width, height, byte_size, verified_at"
        conn.execute("BEGIN IMMEDIATE")  # all-or-nothing; committed by _connect()
        conn.execute("ALTER TABLE artifacts RENAME TO artifacts_old")
        conn.execute(
            """
            CREATE TABLE artifacts (
                clip_id TEXT NOT NULL, job_id TEXT NOT NULL, sha256 TEXT NOT NULL, path TEXT NOT NULL,
                duration_s REAL, width INTEGER, height INTEGER, byte_size INTEGER, verified_at TEXT NOT NULL,
                PRIMARY KEY (job_id, clip_id)
            )
            """
        )
        conn.execute(f"INSERT OR REPLACE INTO artifacts ({columns}) SELECT {columns} FROM artifacts_old")
        conn.execute("DROP TABLE artifacts_old")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_job ON artifacts(job_id)")
        logger.info("migrated artifacts table to (job_id, clip_id) key")

    # --------------------------------------------------------------------------- Outbox & Checkpoints

    def commit_stage_progress(
        self,
        job_id: str,
        fence: int,
        stage: str,
        pct: int,
        message: str,
        checkpoint_data: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
        seq: int = 0,
        stage_name: Optional[str] = None,
    ) -> str:
        """Atomic commit of stage checkpoint and outbox progress event with monotonic seq."""
        now = datetime.now(timezone.utc).isoformat()

        # Enforce canonical WorkerStage enum value for event schema conformance
        from ytc_protocol.worker_protocol import WorkerStage
        try:
            canonical_stage = WorkerStage(stage).value
        except ValueError:
            canonical_stage = WorkerStage.RUNNING.value

        message = message if len(message) <= MAX_MESSAGE_CHARS else message[: MAX_MESSAGE_CHARS - 1] + "\u2026"
        pct = max(0, min(100, int(pct)))

        with self._connect() as conn:
            with conn:
                actual_seq = seq
                if actual_seq <= 0:
                    cursor = conn.execute(
                        "UPDATE jobs_local SET last_event_seq = last_event_seq + 1 WHERE job_id = ? RETURNING last_event_seq",
                        (str(job_id),),
                    )
                    row = cursor.fetchone()
                    actual_seq = row["last_event_seq"] if row else 1

                eid = event_id or f"evt_{secrets.token_hex(12)}"
                event_payload = {
                    "event_id": eid,
                    "job_id": str(job_id),
                    "fence": fence,
                    "seq": actual_seq,
                    "occurred_at": now,
                    "type": "STAGE_PROGRESS",
                    "stage": canonical_stage,
                    "progress_percent": pct,
                    "message": message,
                }

                if checkpoint_data is not None:
                    chk_stage = stage_name or stage
                    conn.execute(
                        """
                        INSERT INTO stage_checkpoints (job_id, stage, checkpoint_data, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(job_id, stage) DO UPDATE SET checkpoint_data = excluded.checkpoint_data, created_at = excluded.created_at
                        """,
                        (str(job_id), chk_stage, json.dumps(checkpoint_data), now),
                    )
                conn.execute(
                    """
                    INSERT INTO local_outbox (event_id, event_type, job_id, fence, payload_json, created_at, delivery_status)
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
                    """,
                    (eid, "STAGE_PROGRESS", str(job_id), fence, json.dumps(event_payload), now),
                )
        return eid

    def get_stage_checkpoint(self, job_id: str, stage: str) -> Optional[Dict[str, Any]]:
        """Retrieve stored checkpoint data for a specific job stage."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT checkpoint_data FROM stage_checkpoints WHERE job_id = ? AND stage = ?",
                (str(job_id), stage),
            ).fetchone()
            if row and row["checkpoint_data"]:
                try:
                    return json.loads(row["checkpoint_data"])
                except Exception:
                    return None
            return None

    def get_all_stage_checkpoints(self, job_id: str) -> Dict[str, Dict[str, Any]]:
        """Retrieve all completed stage checkpoints for a job."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT stage, checkpoint_data FROM stage_checkpoints WHERE job_id = ?",
                (str(job_id),),
            ).fetchall()
            checkpoints = {}
            for r in rows:
                try:
                    checkpoints[r["stage"]] = json.loads(r["checkpoint_data"])
                except Exception:
                    continue
            return checkpoints

    def enqueue_outbox_event(self, event_dict: Dict[str, Any]) -> str:
        """Enqueue an event (like JOB_SUCCEEDED, JOB_FAILED, etc.) to the local outbox."""
        job_id = str(event_dict["job_id"])
        fence = event_dict["fence"]
        ev_type = event_dict["type"]
        now = datetime.now(timezone.utc).isoformat()

        with self._connect() as conn:
            with conn:
                seq = event_dict.get("seq", 0)
                if (seq is None or seq <= 0) and job_id:
                    cursor = conn.execute(
                        "UPDATE jobs_local SET last_event_seq = last_event_seq + 1 WHERE job_id = ? RETURNING last_event_seq",
                        (job_id,),
                    )
                    row = cursor.fetchone()
                    event_dict["seq"] = row["last_event_seq"] if row else 1

                eid = event_dict.get("event_id") or f"evt_{secrets.token_hex(12)}"
                event_dict["event_id"] = eid

                conn.execute(
                    """
                    INSERT INTO local_outbox (event_id, event_type, job_id, fence, payload_json, created_at, delivery_status)
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
                    ON CONFLICT(event_id) DO NOTHING
                    """,
                    (eid, ev_type, job_id, fence, json.dumps(event_dict), now),
                )
        return eid

    def finish_job(self, event: Dict[str, Any], state: str) -> str:
        """Store a terminal event and the job's local state atomically, with the next sequence number."""
        job_id, now = str(event["job_id"]), datetime.now(timezone.utc).isoformat()
        eid = f"evt_{secrets.token_hex(12)}"
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE jobs_local SET last_event_seq = last_event_seq + 1, state = ?, updated_at = ? "
                "WHERE job_id = ? RETURNING last_event_seq",
                (state, now, job_id),
            ).fetchone()
            payload = {**event, "event_id": eid, "job_id": job_id, "seq": row["last_event_seq"] if row else 1,
                       "occurred_at": now}
            WORKER_EVENT_ADAPTER.validate_python(payload)
            conn.execute(
                "INSERT INTO local_outbox (event_id, event_type, job_id, fence, payload_json, created_at, delivery_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'PENDING')",
                (eid, payload["type"], job_id, payload["fence"], json.dumps(payload), now),
            )
        return eid

    def fetch_deliverable_events(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Unacked events that satisfy the wire contract. Anything else is dead-lettered, never sent:
        one malformed event must not be able to stop heartbeats and lease renewals."""
        good: List[Dict[str, Any]] = []
        bad: List[Dict[str, Any]] = []
        for event in self.fetch_unacked_events(limit):
            try:
                WORKER_EVENT_ADAPTER.validate_python(event)
                good.append(event)
            except ValidationError as exc:
                logger.error("dead-lettering malformed outbox event %s", event.get("event_id"))
                bad.append({"event_id": event.get("event_id"), "code": "LOCAL_INVALID",
                            "detail": f"{exc.error_count()} contract violations"})
        self.quarantine_events(bad)
        return good

    def fetch_unacked_events(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Fetch pending unacknowledged events from outbox, excluding quarantined events."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_id, payload_json
                FROM local_outbox
                WHERE acked_at IS NULL AND quarantined_at IS NULL
                ORDER BY rowid ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    def mark_events_acked(self, event_ids: List[str]) -> None:
        """Mark outbox events as acknowledged by the cloud."""
        if not event_ids:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                conn.executemany(
                    "UPDATE local_outbox SET acked_at = ?, delivery_status = 'ACKED' WHERE event_id = ?",
                    [(now, eid) for eid in event_ids],
                )

    def quarantine_events(self, rejections: List[Any]) -> None:
        """Quarantine rejected outbox events into a dead-letter state so they do not block future events."""
        if not rejections:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                for r in rejections:
                    eid = getattr(r, "event_id", None) or (r.get("event_id") if isinstance(r, dict) else str(r))
                    code = getattr(r, "code", "") or (r.get("code", "") if isinstance(r, dict) else "REJECTED")
                    detail = getattr(r, "detail", "") or (r.get("detail", "") if isinstance(r, dict) else "")
                    conn.execute(
                        """
                        UPDATE local_outbox
                        SET quarantined_at = ?, quarantine_reason = ?, delivery_status = 'QUARANTINED'
                        WHERE event_id = ?
                        """,
                        (now, f"{code}: {detail}".strip(": "), eid),
                    )

    def get_quarantined_events(self) -> List[Dict[str, Any]]:
        """Retrieve all dead-lettered quarantined events for diagnostic inspection."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM local_outbox WHERE quarantined_at IS NOT NULL ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    # --------------------------------------------------------------------------- Pending sync request

    def save_pending_sync(self, key: str, body: bytes, created_at: float) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO pending_sync (id, idempotency_key, body, created_at) VALUES (1, ?, ?, ?)",
                         (key, body, created_at))

    def load_pending_sync(self) -> Optional[tuple[str, bytes, float]]:
        with self._connect() as conn:
            row = conn.execute("SELECT idempotency_key, body, created_at FROM pending_sync WHERE id = 1").fetchone()
            return (row["idempotency_key"], bytes(row["body"]), row["created_at"]) if row else None

    def clear_pending_sync(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM pending_sync")

    def prune(self, keep_days: int = 14) -> None:
        """Bound local growth: drop delivered and dead-lettered events and stale checkpoints."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM local_outbox WHERE acked_at < ? OR quarantined_at < ?", (cutoff, cutoff))
            conn.execute("DELETE FROM stage_checkpoints WHERE created_at < ?", (cutoff,))

    def delete_checkpoints(self, job_id: str, stages: List[str]) -> None:
        with self._connect() as conn:
            conn.executemany("DELETE FROM stage_checkpoints WHERE job_id = ? AND stage = ?",
                             [(str(job_id), stage) for stage in stages])

    # --------------------------------------------------------------------------- Local Jobs

    def save_job(self, job_id: str, fence: int, spec: Dict[str, Any], state: str = "LEASED") -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO jobs_local (job_id, fence, spec_json, state, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET fence = excluded.fence, spec_json = excluded.spec_json,
                        state = excluded.state, updated_at = excluded.updated_at
                    """,
                    (job_id, fence, json.dumps(spec), state, now, now),
                )

    def update_job_state(self, job_id: str, state: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    "UPDATE jobs_local SET state = ?, updated_at = ? WHERE job_id = ?",
                    (state, now, job_id),
                )

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs_local WHERE job_id = ?", (job_id,)).fetchone()
            if row:
                return {
                    "job_id": row["job_id"],
                    "fence": row["fence"],
                    "spec": json.loads(row["spec_json"]),
                    "state": row["state"],
                }
            return None

    # --------------------------------------------------------------------------- Artifacts

    def record_artifact(
        self,
        clip_id: str,
        job_id: str,
        sha256: str,
        path: str,
        duration_s: float,
        width: int,
        height: int,
        byte_size: int,
    ) -> None:
        """Persist verified artifact metadata using composite (job_id, clip_id) identity."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO artifacts (clip_id, job_id, sha256, path, duration_s, width, height, byte_size, verified_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id, clip_id) DO UPDATE SET
                        sha256 = excluded.sha256,
                        path = excluded.path,
                        duration_s = excluded.duration_s,
                        width = excluded.width,
                        height = excluded.height,
                        byte_size = excluded.byte_size,
                        verified_at = excluded.verified_at
                    """,
                    (str(clip_id), str(job_id), sha256, str(path), duration_s, width, height, byte_size, now),
                )

    def get_artifact(self, clip_id: str, job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            if job_id:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE clip_id = ? AND job_id = ?",
                    (str(clip_id), str(job_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE clip_id = ? ORDER BY verified_at DESC LIMIT 1",
                    (str(clip_id),),
                ).fetchone()
            if row:
                return dict(row)
            return None

    def find_artifact(self, clip_id: str, sha256: str) -> Optional[Dict[str, Any]]:
        """The locally rendered artifact with exactly this content, whichever job produced it."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE clip_id = ? AND sha256 = ? ORDER BY verified_at DESC LIMIT 1",
                (clip_id, sha256),
            ).fetchone()
            return dict(row) if row else None

    def get_job_artifacts(self, job_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM artifacts WHERE job_id = ?", (job_id,)).fetchall()
            return [dict(r) for r in rows]

    # --------------------------------------------------------------------------- Quota Ledger

    def record_quota_usage(self, platform: str, points: int, action: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    "INSERT INTO quota_ledger (platform, points, action, recorded_at) VALUES (?, ?, ?, ?)",
                    (platform, points, action, now),
                )

    @staticmethod
    def _quota_day_start(platform: str) -> str:
        """YouTube quota resets at midnight Pacific time; everything else is counted per UTC day."""
        now = datetime.now(timezone.utc)
        if platform == "youtube":
            try:
                zone: Any = ZoneInfo("America/Los_Angeles")
            except ZoneInfoNotFoundError:  # Windows without tzdata
                zone = timezone(timedelta(hours=-8))
            now = now.astimezone(zone)
        return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()

    def get_daily_quota_points(self, platform: str) -> int:
        with self._connect() as conn:
            val = conn.execute(
                "SELECT sum(points) FROM quota_ledger WHERE platform = ? AND recorded_at >= ?",
                (platform, self._quota_day_start(platform)),
            ).fetchone()[0]
            return int(val or 0)

    def reserve_quota(self, platform: str, points: int, action: str, threshold: int) -> Optional[int]:
        """Atomically reserve points. Returns the new total, or ``None`` if it would pass ``threshold``."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO quota_ledger (platform, points, action, recorded_at)
                SELECT ?, ?, ?, ?
                WHERE (SELECT coalesce(sum(points), 0) FROM quota_ledger WHERE platform = ? AND recorded_at >= ?) + ? <= ?
                RETURNING id
                """,
                (platform, points, action, now, platform, self._quota_day_start(platform), points, threshold),
            ).fetchone()
            if row is None:
                return None
        return self.get_daily_quota_points(platform)

    # --------------------------------------------------------------------------- Publish Intents

    #: States from which a *new* attempt is provably safe (nothing was ever sent).
    _RESTARTABLE = ("INITIALIZING", "NOT_SENT")

    def record_publish_intent(
        self,
        intent_id: str,
        clip_id: str,
        platform: str,
        state: str,
        artifact_sha256: str,
        metadata_hash: str = "",
    ) -> None:
        """Begin an attempt. Refuses to touch an intent whose outcome is unknown or already published."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO publish_intents_local
                    (intent_id, clip_id, platform, state, artifact_sha256, metadata_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    state = excluded.state, artifact_sha256 = excluded.artifact_sha256,
                    metadata_hash = excluded.metadata_hash, updated_at = excluded.updated_at, detail_json = '{}'
                WHERE publish_intents_local.state IN ('INITIALIZING', 'NOT_SENT')
                RETURNING state
                """,
                (intent_id, clip_id, platform, state, artifact_sha256, metadata_hash, now),
            ).fetchone()
            if row is None:
                current = conn.execute("SELECT state FROM publish_intents_local WHERE intent_id = ?",
                                       (intent_id,)).fetchone()
                raise PublishStateConflict(intent_id, current["state"])

    def update_publish_intent_state(self, intent_id: str, state: str, detail: Optional[Dict[str, Any]] = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if detail is not None:
                row = conn.execute("SELECT detail_json FROM publish_intents_local WHERE intent_id = ?",
                                   (intent_id,)).fetchone()
                merged = {**(json.loads(row["detail_json"]) if row else {}), **detail}
                conn.execute("UPDATE publish_intents_local SET detail_json = ? WHERE intent_id = ?",
                             (json.dumps(merged), intent_id))
            conn.execute("UPDATE publish_intents_local SET state = ?, updated_at = ? WHERE intent_id = ?",
                         (state, now, intent_id))

    def get_publish_intent(self, intent_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM publish_intents_local WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["detail"] = json.loads(result.pop("detail_json") or "{}")
            return result
