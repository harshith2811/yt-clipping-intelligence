# 04 — Persistence, Distributed State & Lease Protocol (V3.1 Hardened)

## 1. The Dual-Persistence Architecture

To guarantee both **zero-cost cloud scalability** and **100% offline edge autonomy**, state is partitioned strictly between two databases:

```
┌────────────────────────────────────────────────────────────────────────┐
│                   CLOUD DATABASE: SUPABASE POSTGRESQL                  │
│                                                                        │
│  Owns: Multi-tenant metadata, user auth, device pairing, typed command  │
│        queue, human approval revisions, and quota accounting.          │
│  Size: < 50 MB total (< 10% of free 500 MB limit).                    │
│  Contains ZERO raw media, ZERO file paths, ZERO binary blobs.          │
└───────────────────────────────────▲────────────────────────────────────┘
                                    │
               WSS Realtime Push (<500ms) + POST /worker/sync
                                    │
┌───────────────────────────────────▼────────────────────────────────────┐
│                    EDGE DATABASE: LOCAL SQLITE (WAL)                   │
│                                                                        │
│  Owns: Physical file references, on-disk manifests, stage checkpoints, │
│        local event outbox, resumable chunk offsets, and token vault.   │
│  Mode: PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;               │
│  Single coordinated writer; 100% functional during cloud outages.      │
└────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Cloud Relational Model (PostgreSQL)

The cloud database contains 14 normalized, indexed tables governed by Row-Level Security (RLS):

```sql
-- Core Distributed Job Queue Table
CREATE TABLE private.jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES public.workspaces(id) ON DELETE CASCADE,
    project_id UUID NOT NULL REFERENCES public.projects(id) ON DELETE CASCADE,
    device_id UUID REFERENCES public.devices(id) ON DELETE SET NULL,
    job_type TEXT NOT NULL CHECK (job_type IN ('ANALYZE', 'RENDER', 'GENERATE_PREVIEW', 'PUBLISH', 'RECONCILE')),
    state TEXT NOT NULL CHECK (state IN ('QUEUED', 'LEASED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'RETRY_WAIT', 'BLOCKED_RESOURCE', 'BLOCKED_NETWORK', 'BLOCKED_POLICY', 'CANCELED')),
    stage TEXT NOT NULL,
    revision_id UUID REFERENCES public.clip_revisions(id),
    priority INTEGER NOT NULL DEFAULT 5,
    fence BIGINT NOT NULL DEFAULT 0,
    lease_expires_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Partial index for instantaneous atomic queue claims
CREATE INDEX idx_jobs_claimable 
ON private.jobs (device_id, priority DESC, available_at, created_at)
WHERE state = 'QUEUED' AND cancel_requested = FALSE;

-- Index for detecting stale expired leases
CREATE INDEX idx_jobs_expired_leases
ON private.jobs (state, lease_expires_at)
WHERE state IN ('LEASED', 'RUNNING');
```

---

## 3. Atomic Lease Protocol & Monotonic Fencing

### 3.1 The Split-Brain Dilemma
In distributed systems, a slow or stalled worker might resume processing after its lease has expired, overwriting newer revisions or duplicate-rendering clips. Architecture V3.1 solves this using **Monotonic Fencing Tokens**.

### 3.2 The Atomic Claim Query
When an edge worker claims a job, the cloud control plane runs an atomic transaction using row-level locking:

```sql
WITH next_job AS (
    SELECT id 
    FROM private.jobs
    WHERE (device_id = :authorized_device_id OR device_id IS NULL)
      AND workspace_id = :authorized_workspace_id
      AND state = 'QUEUED'
      AND available_at <= now()
      AND cancel_requested = FALSE
    ORDER BY priority DESC, available_at ASC, created_at ASC
    FOR UPDATE SKIP LOCKED 
    LIMIT 1
)
UPDATE private.jobs AS j
SET 
    state = 'LEASED',
    device_id = :authorized_device_id,
    fence = j.fence + 1,                                -- Monotonic fencing token
    lease_expires_at = now() + interval '120 seconds',  -- 120s TTL
    attempts = j.attempts + 1,
    updated_at = now()
FROM next_job n 
WHERE j.id = n.id
RETURNING j.id, j.job_type, j.fence, j.lease_expires_at;
```

---

## 4. Local SQLite Outbox Pattern (Zero-Loss Offline Telemetry)

When internet drops, the worker must never lose stage progress, render manifests, or publishing receipts.

Architecture V3.1 introduces a durable **SQLite Local Outbox**:

```sql
CREATE TABLE IF NOT EXISTS local_outbox (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    job_id TEXT NOT NULL,
    fence INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_unacked ON local_outbox(acked_at) WHERE acked_at IS NULL;
```

### Outbox Commit Transaction:
When any pipeline stage finishes:
1. The stage checkpoint is committed to `stage_checkpoints`.
2. An outbox event (`STAGE_COMPLETED`) is inserted into `local_outbox`.
3. Both happen within the **same atomic SQLite transaction**.
4. When internet returns, the sync loop drains unacknowledged events and marks `acked_at = now()`, guaranteeing **100% at-least-once delivery**.

---

## 5. Crash & Reboot Resumption Flow

If a Windows Update reboots the machine mid-render:
1. Windows Task Scheduler starts `python -m yt_clipping.worker run` automatically.
2. The daemon checks `data/checkpoints/` and finds the active job manifest.
3. If `clip_c1.mp4` is already rendered and passed QA, it **skips re-rendering Clip 1**.
4. If `clip_c2.mp4.part` was interrupted, it cleans up the partial file and resumes encoding Clip 2 from its cached keyframe trajectory.
5. The worker immediately heartbeats the cloud, renewing its lease without dropping the job.

---

## 6. Repository Quirk 1 Resolution: Server Restart Lease Recovery

### The Bug in Previous Code (`job_manager.py:107–116`)
```python
# PREVIOUS BUGGY CODE:
conn.execute(
    """
    UPDATE render_jobs
    SET status = 'failed',
        message = 'Render interrupted by server restart',
        error = 'Process restart'
    WHERE status IN ('rendering', 'queued')
    """
)
```
*Why this broke distributed workers:* If the cloud container restarted or cycled, it marked all in-flight and queued jobs as `failed`, destroying user renders that were actively running on local edge workstations!

### The Architecture V3.1 Fix
```python
# V3.1 DISTRIBUTED RECOVERY:
conn.execute(
    """
    UPDATE render_jobs
    SET status = 'queued',
        worker_id = NULL,
        lease_expires_at = NULL,
        message = 'Lease reset for worker re-claim after server restart'
    WHERE status = 'rendering'
      AND (lease_expires_at IS NULL OR lease_expires_at < datetime('now'))
    """
)
```
Jobs with expired leases are smoothly returned to `QUEUED`. When the local edge worker heartbeats, it either re-claims the lease or reconciles its completed artifact from disk.
