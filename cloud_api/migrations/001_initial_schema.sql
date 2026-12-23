-- =============================================================================
-- 001_initial_schema.sql — YT-Clipper Cloud Control Plane (Architecture V3.1)
--
-- Target: Supabase PostgreSQL 15+ (also runs on vanilla PostgreSQL 15 provided the
-- Supabase built-ins `auth.uid()`, `auth.jwt()` and the roles `anon`,
-- `authenticated`, `service_role` exist).
--
-- Trust model
--   * Browser / PostgREST / Realtime traffic runs as `anon` or `authenticated`
--     and is fenced by Row-Level Security bound to `workspace_id` (Invariant 6).
--   * The Render API connects with the database owner role, authorizes every
--     request explicitly, and is the only writer for leases, devices and events.
--   * Secrets (device token hashes, pairing codes, idempotency records) live in
--     the `private` schema, which is never exposed through PostgREST.
--   * The database holds ZERO media, ZERO file paths and ZERO social credentials.
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS private;
REVOKE ALL ON SCHEMA private FROM PUBLIC;
REVOKE ALL ON SCHEMA private FROM anon, authenticated;

-- -----------------------------------------------------------------------------
-- Helpers
-- -----------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION private.role_rank(role_name text)
RETURNS integer
LANGUAGE sql IMMUTABLE STRICT
SET search_path = ''
AS $$
    SELECT CASE role_name
        WHEN 'viewer' THEN 1
        WHEN 'editor' THEN 2
        WHEN 'admin'  THEN 3
        WHEN 'owner'  THEN 4
        ELSE 0
    END
$$;

CREATE OR REPLACE FUNCTION private.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END
$$;

-- -----------------------------------------------------------------------------
-- Tenancy: workspaces & memberships
-- -----------------------------------------------------------------------------

CREATE TABLE public.workspaces (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                 text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
    owner_user_id        uuid NOT NULL REFERENCES auth.users (id) ON DELETE RESTRICT,
    daily_job_limit      integer NOT NULL DEFAULT 10 CHECK (daily_job_limit BETWEEN 0 AND 1000),
    max_queued_jobs      integer NOT NULL DEFAULT 20 CHECK (max_queued_jobs BETWEEN 0 AND 1000),
    daily_preview_limit  integer NOT NULL DEFAULT 10 CHECK (daily_preview_limit BETWEEN 0 AND 1000),
    max_devices          integer NOT NULL DEFAULT 5 CHECK (max_devices BETWEEN 0 AND 100),
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER workspaces_touch BEFORE UPDATE ON public.workspaces
    FOR EACH ROW EXECUTE FUNCTION private.touch_updated_at();

CREATE TABLE public.memberships (
    workspace_id  uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    user_id       uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
    role          text NOT NULL CHECK (role IN ('owner', 'admin', 'editor', 'viewer')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);

CREATE INDEX idx_memberships_user ON public.memberships (user_id);

-- True when the *human* caller holds at least `min_role` in `ws`.
-- SECURITY DEFINER avoids recursive RLS evaluation on memberships.
CREATE OR REPLACE FUNCTION public.ytc_has_role(ws uuid, min_role text)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT coalesce(auth.jwt() ->> 'ytc_kind', '') <> 'device'
       AND EXISTS (
            SELECT 1
            FROM public.memberships m
            WHERE m.workspace_id = ws
              AND m.user_id = auth.uid()
              AND private.role_rank(m.role) >= private.role_rank(min_role)
       )
$$;

-- The creator of a workspace automatically becomes its owner.
CREATE OR REPLACE FUNCTION private.workspaces_after_insert()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    INSERT INTO public.memberships (workspace_id, user_id, role)
    VALUES (NEW.id, NEW.owner_user_id, 'owner')
    ON CONFLICT (workspace_id, user_id) DO UPDATE SET role = 'owner';
    RETURN NEW;
END
$$;

CREATE TRIGGER workspaces_owner_membership AFTER INSERT ON public.workspaces
    FOR EACH ROW EXECUTE FUNCTION private.workspaces_after_insert();

-- -----------------------------------------------------------------------------
-- Devices (edge workstations) & secrets
-- -----------------------------------------------------------------------------

CREATE TABLE public.devices (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    hostname          text NOT NULL CHECK (hostname ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$'),
    label             text CHECK (label IS NULL OR char_length(label) BETWEEN 1 AND 80),
    public_key        text NOT NULL UNIQUE,
    hardware_profile  jsonb NOT NULL,
    assigned_profile  text NOT NULL CHECK (assigned_profile IN
                        ('balanced', 'hybrid_low_vram', 'eco_cpu', 'minimal', 'apple_silicon', 'linux_cpu')),
    worker_version    text,
    capacity          jsonb,
    realtime_connected boolean NOT NULL DEFAULT false,
    last_seen_at      timestamptz,
    paired_by         uuid REFERENCES auth.users (id) ON DELETE SET NULL,
    paired_at         timestamptz NOT NULL DEFAULT now(),
    revoked_at        timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_devices_workspace ON public.devices (workspace_id) WHERE revoked_at IS NULL;

CREATE TRIGGER devices_touch BEFORE UPDATE ON public.devices
    FOR EACH ROW EXECUTE FUNCTION private.touch_updated_at();

-- Revocation is permanent: a revoked device must re-pair with a new identity.
CREATE OR REPLACE FUNCTION private.devices_guard_revocation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
        RAISE EXCEPTION 'device % is permanently revoked', OLD.id USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER devices_revocation_guard BEFORE UPDATE ON public.devices
    FOR EACH ROW EXECUTE FUNCTION private.devices_guard_revocation();

CREATE OR REPLACE FUNCTION public.ytc_device_active(dev uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT EXISTS (SELECT 1 FROM public.devices d WHERE d.id = dev AND d.revoked_at IS NULL)
$$;

-- Only SHA-256 digests of 256-bit device tokens are ever stored.
CREATE TABLE private.device_credentials (
    device_id   uuid PRIMARY KEY REFERENCES public.devices (id) ON DELETE CASCADE,
    token_hash  bytea NOT NULL CHECK (octet_length(token_hash) = 32),
    issued_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE private.pairing_sessions (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id         uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    code_hash            bytea NOT NULL UNIQUE CHECK (octet_length(code_hash) = 32),
    created_by           uuid NOT NULL,
    created_at           timestamptz NOT NULL DEFAULT now(),
    expires_at           timestamptz NOT NULL,
    consumed_at          timestamptz,
    consumed_device_id   uuid REFERENCES public.devices (id) ON DELETE SET NULL,
    consumed_public_key  text,
    CHECK (expires_at > created_at AND expires_at <= created_at + interval '15 minutes')
);

CREATE INDEX idx_pairing_sessions_open ON private.pairing_sessions (workspace_id, expires_at)
    WHERE consumed_at IS NULL;

-- -----------------------------------------------------------------------------
-- Distributed job queue with monotonic fencing (Invariant 2)
-- -----------------------------------------------------------------------------

CREATE TABLE public.jobs (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    -- Optional pin to a specific workstation chosen by the user.
    device_id         uuid REFERENCES public.devices (id) ON DELETE SET NULL,
    -- Current lease holder (set only while LEASED / RUNNING).
    lease_device_id   uuid REFERENCES public.devices (id) ON DELETE SET NULL,
    job_type          text NOT NULL CHECK (job_type IN ('ANALYZE', 'RENDER', 'GENERATE_PREVIEW', 'PUBLISH', 'RECONCILE')),
    state             text NOT NULL DEFAULT 'QUEUED' CHECK (state IN
                        ('QUEUED', 'LEASED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'RETRY_WAIT',
                         'BLOCKED_RESOURCE', 'BLOCKED_NETWORK', 'BLOCKED_POLICY', 'CANCELED')),
    stage             text NOT NULL DEFAULT 'QUEUED',
    priority          integer NOT NULL DEFAULT 5 CHECK (priority BETWEEN 1 AND 9),
    payload           jsonb NOT NULL DEFAULT '{}'::jsonb
                        CHECK (jsonb_typeof(payload) = 'object' AND pg_column_size(payload) <= 16384),
    result            jsonb,
    error             jsonb,
    progress_percent  smallint NOT NULL DEFAULT 0 CHECK (progress_percent BETWEEN 0 AND 100),
    fence_seq         bigint NOT NULL DEFAULT 0 CHECK (fence_seq >= 0),
    lease_expires_at  timestamptz,
    attempts          integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts      integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 10),
    cancel_requested  boolean NOT NULL DEFAULT false,
    last_event_seq    bigint NOT NULL DEFAULT -1,
    available_at      timestamptz NOT NULL DEFAULT now(),
    created_by        uuid,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    started_at        timestamptz,
    finished_at       timestamptz,
    -- A lease exists if and only if the job is LEASED or RUNNING.
    CONSTRAINT jobs_lease_consistency CHECK (
        (state IN ('LEASED', 'RUNNING')) = (lease_device_id IS NOT NULL AND lease_expires_at IS NOT NULL)
    )
);

CREATE INDEX idx_jobs_claimable ON public.jobs (workspace_id, priority DESC, available_at, created_at)
    WHERE state IN ('QUEUED', 'RETRY_WAIT', 'BLOCKED_RESOURCE', 'BLOCKED_NETWORK') AND cancel_requested = false;
CREATE INDEX idx_jobs_expired_leases ON public.jobs (workspace_id, lease_expires_at)
    WHERE state IN ('LEASED', 'RUNNING');
CREATE INDEX idx_jobs_lease_device ON public.jobs (lease_device_id) WHERE lease_device_id IS NOT NULL;
CREATE INDEX idx_jobs_workspace_created ON public.jobs (workspace_id, created_at DESC);

CREATE TRIGGER jobs_touch BEFORE UPDATE ON public.jobs
    FOR EACH ROW EXECUTE FUNCTION private.touch_updated_at();

-- Normalizes every new job and enforces durable workspace quotas, regardless of
-- whether the row came from the API or straight from a Supabase client.
CREATE OR REPLACE FUNCTION private.jobs_before_insert()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    ws public.workspaces%ROWTYPE;
    created_today integer;
    outstanding integer;
BEGIN
    SELECT * INTO ws FROM public.workspaces WHERE id = NEW.workspace_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'workspace % does not exist', NEW.workspace_id USING ERRCODE = '23503';
    END IF;

    IF NEW.device_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM public.devices d
        WHERE d.id = NEW.device_id AND d.workspace_id = NEW.workspace_id AND d.revoked_at IS NULL
    ) THEN
        RAISE EXCEPTION 'device % is not an active device of workspace %', NEW.device_id, NEW.workspace_id
            USING ERRCODE = '42501';
    END IF;

    -- Server-owned columns can never be chosen by the inserter.
    NEW.state            := 'QUEUED';
    NEW.stage            := 'QUEUED';
    NEW.lease_device_id  := NULL;
    NEW.lease_expires_at := NULL;
    NEW.fence_seq        := 0;
    NEW.attempts         := 0;
    NEW.cancel_requested := false;
    NEW.last_event_seq   := -1;
    NEW.progress_percent := 0;
    NEW.result           := NULL;
    NEW.error            := NULL;
    NEW.started_at       := NULL;
    NEW.finished_at      := NULL;
    NEW.created_at       := now();
    NEW.updated_at       := now();
    NEW.available_at     := now();
    NEW.created_by       := coalesce(NEW.created_by, auth.uid());

    PERFORM pg_advisory_xact_lock(hashtextextended('ytc:jobs:' || NEW.workspace_id::text, 0));

    SELECT count(*) INTO created_today
    FROM public.jobs
    WHERE workspace_id = NEW.workspace_id
      AND created_at >= (date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC');
    IF created_today >= ws.daily_job_limit THEN
        RAISE EXCEPTION 'QUOTA_EXCEEDED: daily job limit (%) reached for workspace', ws.daily_job_limit
            USING ERRCODE = 'YC429';
    END IF;

    SELECT count(*) INTO outstanding
    FROM public.jobs
    WHERE workspace_id = NEW.workspace_id
      AND state IN ('QUEUED', 'LEASED', 'RUNNING', 'RETRY_WAIT', 'BLOCKED_RESOURCE', 'BLOCKED_NETWORK');
    IF outstanding >= ws.max_queued_jobs THEN
        RAISE EXCEPTION 'QUOTA_EXCEEDED: outstanding job limit (%) reached for workspace', ws.max_queued_jobs
            USING ERRCODE = 'YC429';
    END IF;

    RETURN NEW;
END
$$;

CREATE TRIGGER jobs_normalize_insert BEFORE INSERT ON public.jobs
    FOR EACH ROW EXECUTE FUNCTION private.jobs_before_insert();

-- Cancellation is one-way. Jobs not currently leased cancel immediately; leased
-- jobs are told to stop via a CANCEL_JOB command on their next sync.
CREATE OR REPLACE FUNCTION private.jobs_before_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    IF OLD.cancel_requested AND NOT NEW.cancel_requested THEN
        RAISE EXCEPTION 'cancellation cannot be revoked' USING ERRCODE = '42501';
    END IF;
    IF NEW.fence_seq < OLD.fence_seq THEN
        RAISE EXCEPTION 'fence_seq is monotonic (% -> %)', OLD.fence_seq, NEW.fence_seq USING ERRCODE = '42501';
    END IF;
    IF NEW.cancel_requested AND NOT OLD.cancel_requested
       AND OLD.state IN ('QUEUED', 'RETRY_WAIT', 'BLOCKED_RESOURCE', 'BLOCKED_NETWORK', 'BLOCKED_POLICY') THEN
        NEW.state := 'CANCELED';
        NEW.finished_at := now();
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER jobs_guard_update BEFORE UPDATE ON public.jobs
    FOR EACH ROW EXECUTE FUNCTION private.jobs_before_update();

-- Lease history: one row per granted fence.
CREATE TABLE public.job_leases (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id          uuid NOT NULL REFERENCES public.jobs (id) ON DELETE CASCADE,
    workspace_id    uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    device_id       uuid REFERENCES public.devices (id) ON DELETE SET NULL,
    fence_seq       bigint NOT NULL CHECK (fence_seq >= 1),
    granted_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    released_at     timestamptz,
    release_reason  text CHECK (release_reason IS NULL OR release_reason IN
                      ('SUCCEEDED', 'FAILED', 'RETRY', 'BLOCKED', 'CANCELED', 'EXPIRED')),
    UNIQUE (job_id, fence_seq)
);

CREATE INDEX idx_job_leases_workspace ON public.job_leases (workspace_id, granted_at DESC);

-- Every event a worker submits, accepted or rejected (idempotency + audit of progress).
CREATE TABLE public.job_events (
    device_id       uuid NOT NULL REFERENCES public.devices (id) ON DELETE CASCADE,
    event_id        text NOT NULL CHECK (event_id ~ '^evt_[A-Za-z0-9]{8,48}$'),
    job_id          uuid NOT NULL,
    workspace_id    uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    fence_seq       bigint NOT NULL,
    seq             bigint NOT NULL,
    event_type      text NOT NULL,
    accepted        boolean NOT NULL,
    rejection_code  text,
    payload         jsonb NOT NULL CHECK (pg_column_size(payload) <= 32768),
    received_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (device_id, event_id),
    CHECK (accepted = (rejection_code IS NULL))
);

CREATE INDEX idx_job_events_job ON public.job_events (job_id, received_at DESC);
CREATE INDEX idx_job_events_received ON public.job_events (received_at);

-- Returns expired leases to the queue (or FAILED when attempts are exhausted).
-- Fence values are never reset, so any straggling holder stays fenced out.
CREATE OR REPLACE FUNCTION public.ytc_reap_expired_leases(ws uuid DEFAULT NULL)
RETURNS TABLE (job_id uuid, new_state text, fence_seq bigint)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
#variable_conflict use_column
BEGIN
    RETURN QUERY
    WITH expired AS (
        SELECT j.id
        FROM public.jobs j
        WHERE j.state IN ('LEASED', 'RUNNING')
          AND j.lease_expires_at < now()
          AND (ws IS NULL OR j.workspace_id = ws)
        FOR UPDATE SKIP LOCKED
    ),
    updated AS (
        UPDATE public.jobs j
        SET state = CASE WHEN j.attempts >= j.max_attempts THEN 'FAILED' ELSE 'QUEUED' END,
            lease_device_id = NULL,
            lease_expires_at = NULL,
            available_at = now(),
            finished_at = CASE WHEN j.attempts >= j.max_attempts THEN now() ELSE NULL END,
            error = jsonb_build_object('code', 'LEASE_EXPIRED',
                                       'message', 'Worker lease expired without renewal',
                                       'fence', j.fence_seq)
        FROM expired e
        WHERE j.id = e.id
        RETURNING j.id, j.state, j.fence_seq
    ),
    released AS (
        UPDATE public.job_leases l
        SET released_at = now(), release_reason = 'EXPIRED'
        FROM updated u
        WHERE l.job_id = u.id AND l.fence_seq = u.fence_seq AND l.released_at IS NULL
    )
    SELECT u.id, u.state, u.fence_seq FROM updated u;
END
$$;

-- -----------------------------------------------------------------------------
-- Ephemeral 720p review proxies (Invariants 9 & 10)
-- -----------------------------------------------------------------------------

CREATE TABLE public.previews (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id          uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    job_id                uuid NOT NULL REFERENCES public.jobs (id) ON DELETE CASCADE,
    device_id             uuid REFERENCES public.devices (id) ON DELETE SET NULL,
    clip_id               text NOT NULL CHECK (clip_id ~ '^[A-Za-z0-9_-]{1,64}_c[0-9]{1,3}$'),
    kind                  text NOT NULL CHECK (kind IN ('video', 'poster')),
    object_path           text NOT NULL UNIQUE,
    content_type          text NOT NULL CHECK (content_type IN ('video/mp4', 'image/webp')),
    byte_size             integer NOT NULL CHECK (byte_size > 0),
    width                 integer NOT NULL CHECK (width BETWEEN 1 AND 720),
    height                integer NOT NULL CHECK (height BETWEEN 1 AND 1280),
    duration_s            numeric(7, 3) CHECK (duration_s IS NULL OR (duration_s > 0 AND duration_s <= 180)),
    sha256                text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    status                text NOT NULL DEFAULT 'GRANTED' CHECK (status IN ('GRANTED', 'UPLOADED', 'EXPIRED', 'DELETED')),
    created_at            timestamptz NOT NULL DEFAULT now(),
    retention_expires_at  timestamptz NOT NULL DEFAULT now() + interval '24 hours',
    CHECK (retention_expires_at <= created_at + interval '24 hours'),
    CHECK (
        (kind = 'video'  AND content_type = 'video/mp4'  AND byte_size <= 2621440 AND duration_s IS NOT NULL) OR
        (kind = 'poster' AND content_type = 'image/webp' AND byte_size <= 262144  AND duration_s IS NULL)
    )
);

CREATE INDEX idx_previews_workspace_created ON public.previews (workspace_id, created_at DESC);
CREATE INDEX idx_previews_clip ON public.previews (job_id, clip_id, kind);
CREATE INDEX idx_previews_retention ON public.previews (retention_expires_at) WHERE status IN ('GRANTED', 'UPLOADED');

-- -----------------------------------------------------------------------------
-- Publish intents (Invariants 3 & 7). Writers arrive in Phase 4; the approval
-- gate is enforced structurally from day one.
-- -----------------------------------------------------------------------------

CREATE TABLE public.publish_intents (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id       uuid NOT NULL REFERENCES public.workspaces (id) ON DELETE CASCADE,
    job_id             uuid REFERENCES public.jobs (id) ON DELETE SET NULL,
    clip_id            text NOT NULL CHECK (clip_id ~ '^[A-Za-z0-9_-]{1,64}_c[0-9]{1,3}$'),
    platform           text NOT NULL CHECK (platform IN ('youtube', 'instagram', 'facebook', 'tiktok')),
    destination_ref    text NOT NULL CHECK (char_length(destination_ref) BETWEEN 1 AND 128),
    state              text NOT NULL DEFAULT 'REVIEW_REQUIRED' CHECK (state IN
                         ('REVIEW_REQUIRED', 'APPROVED', 'PUBLISHING', 'PUBLISHED',
                          'RECONCILE_REQUIRED', 'FAILED', 'CANCELED')),
    idempotency_key    text NOT NULL UNIQUE CHECK (char_length(idempotency_key) BETWEEN 16 AND 128),
    artifact_sha256    text CHECK (artifact_sha256 IS NULL OR artifact_sha256 ~ '^[0-9a-f]{64}$'),
    metadata_hash      text CHECK (metadata_hash IS NULL OR metadata_hash ~ '^[0-9a-f]{64}$'),
    approved_by        uuid REFERENCES auth.users (id) ON DELETE SET NULL,
    approved_at        timestamptz,
    provider_video_id  text,
    last_error         jsonb,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    -- No intent may advance past review without a hash-bound human approval.
    CONSTRAINT publish_requires_approval CHECK (
        state IN ('REVIEW_REQUIRED', 'FAILED', 'CANCELED')
        OR (approved_by IS NOT NULL AND approved_at IS NOT NULL
            AND artifact_sha256 IS NOT NULL AND metadata_hash IS NOT NULL)
    )
);

CREATE INDEX idx_publish_intents_workspace ON public.publish_intents (workspace_id, created_at DESC);

CREATE TRIGGER publish_intents_touch BEFORE UPDATE ON public.publish_intents
    FOR EACH ROW EXECUTE FUNCTION private.touch_updated_at();

-- -----------------------------------------------------------------------------
-- Append-only, SHA-256 hash-chained audit trail (Invariant 9)
-- -----------------------------------------------------------------------------

CREATE TABLE public.audit_events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- Intentionally no FK: audit history outlives the workspace it describes.
    workspace_id uuid NOT NULL,
    seq          bigint NOT NULL,
    actor_type   text NOT NULL CHECK (actor_type IN ('user', 'device', 'system')),
    actor_id     text,
    event_type   text NOT NULL CHECK (event_type ~ '^[A-Z][A-Z0-9_]{2,63}$'),
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (pg_column_size(payload) <= 8192),
    created_at   timestamptz NOT NULL DEFAULT now(),
    prev_hash    text NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
    hash         text NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$'),
    UNIQUE (workspace_id, seq)
);

CREATE OR REPLACE FUNCTION private.audit_hash(
    ws uuid, seq bigint, actor_type text, actor_id text, event_type text,
    payload jsonb, created_at timestamptz, prev_hash text)
RETURNS text
LANGUAGE sql IMMUTABLE
SET search_path = ''
AS $$
    SELECT encode(sha256(convert_to(concat_ws('|',
        'ytc-audit-v1',
        ws::text,
        seq::text,
        actor_type,
        coalesce(actor_id, ''),
        event_type,
        payload::text,
        to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        prev_hash), 'UTF8')), 'hex')
$$;

CREATE OR REPLACE FUNCTION private.audit_before_insert()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
DECLARE
    last_seq bigint;
    last_hash text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('ytc:audit:' || NEW.workspace_id::text, 0));
    SELECT a.seq, a.hash INTO last_seq, last_hash
    FROM public.audit_events a
    WHERE a.workspace_id = NEW.workspace_id
    ORDER BY a.seq DESC
    LIMIT 1;

    NEW.seq        := coalesce(last_seq, 0) + 1;
    NEW.prev_hash  := coalesce(last_hash, repeat('0', 64));
    NEW.created_at := now();
    NEW.hash       := private.audit_hash(NEW.workspace_id, NEW.seq, NEW.actor_type, NEW.actor_id,
                                         NEW.event_type, NEW.payload, NEW.created_at, NEW.prev_hash);
    RETURN NEW;
END
$$;

CREATE TRIGGER audit_chain BEFORE INSERT ON public.audit_events
    FOR EACH ROW EXECUTE FUNCTION private.audit_before_insert();

CREATE OR REPLACE FUNCTION private.audit_reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP USING ERRCODE = '42501';
END
$$;

CREATE TRIGGER audit_no_update BEFORE UPDATE OR DELETE ON public.audit_events
    FOR EACH ROW EXECUTE FUNCTION private.audit_reject_mutation();
CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON public.audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION private.audit_reject_mutation();

CREATE OR REPLACE FUNCTION public.ytc_verify_audit_chain(ws uuid)
RETURNS TABLE (valid boolean, checked bigint, first_invalid_seq bigint)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    rec record;
    expected_prev text := repeat('0', 64);
    expected_seq bigint := 1;
    n bigint := 0;
BEGIN
    FOR rec IN
        SELECT * FROM public.audit_events a WHERE a.workspace_id = ws ORDER BY a.seq
    LOOP
        n := n + 1;
        IF rec.seq <> expected_seq
           OR rec.prev_hash <> expected_prev
           OR rec.hash <> private.audit_hash(rec.workspace_id, rec.seq, rec.actor_type, rec.actor_id,
                                             rec.event_type, rec.payload, rec.created_at, rec.prev_hash) THEN
            RETURN QUERY SELECT false, n, rec.seq;
            RETURN;
        END IF;
        expected_prev := rec.hash;
        expected_seq := expected_seq + 1;
    END LOOP;
    RETURN QUERY SELECT true, n, NULL::bigint;
END
$$;

-- -----------------------------------------------------------------------------
-- Replay shield (Invariant 5)
-- -----------------------------------------------------------------------------

CREATE TABLE private.api_idempotency (
    principal     text NOT NULL,
    idem_key      text NOT NULL,
    request_hash  bytea NOT NULL CHECK (octet_length(request_hash) = 32),
    status_code   integer,
    response      jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (principal, idem_key)
);

CREATE INDEX idx_api_idempotency_created ON private.api_idempotency (created_at);

-- Housekeeping, invoked opportunistically by the API (or by pg_cron if enabled).
CREATE OR REPLACE FUNCTION public.ytc_housekeeping()
RETURNS TABLE (reaped integer, idempotency_purged integer, events_purged integer, pairings_purged integer,
               previews_expired integer)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    r integer; i integer; e integer; p integer; v integer;
BEGIN
    SELECT count(*) INTO r FROM public.ytc_reap_expired_leases(NULL);
    DELETE FROM private.api_idempotency WHERE created_at < now() - interval '24 hours';
    GET DIAGNOSTICS i = ROW_COUNT;
    DELETE FROM public.job_events WHERE received_at < now() - interval '14 days';
    GET DIAGNOSTICS e = ROW_COUNT;
    DELETE FROM private.pairing_sessions WHERE expires_at < now() - interval '1 day';
    GET DIAGNOSTICS p = ROW_COUNT;
    UPDATE public.previews SET status = 'EXPIRED'
    WHERE status IN ('GRANTED', 'UPLOADED') AND retention_expires_at < now();
    GET DIAGNOSTICS v = ROW_COUNT;
    RETURN QUERY SELECT r, i, e, p, v;
END
$$;

-- -----------------------------------------------------------------------------
-- Row-Level Security (Invariant 6)
-- -----------------------------------------------------------------------------

ALTER TABLE public.workspaces       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships      ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.devices          ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.jobs             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.job_leases       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.job_events       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.previews         ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.publish_intents  ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_events     ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.device_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.pairing_sessions   ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.api_idempotency    ENABLE ROW LEVEL SECURITY;

-- Supabase grants broad default privileges on `public`; start from zero.
REVOKE ALL ON public.workspaces, public.memberships, public.devices, public.jobs, public.job_leases,
              public.job_events, public.previews, public.publish_intents, public.audit_events
    FROM anon, authenticated;
REVOKE ALL ON ALL TABLES IN SCHEMA private FROM PUBLIC, anon, authenticated;

-- workspaces
GRANT SELECT ON public.workspaces TO authenticated;
GRANT INSERT (name, owner_user_id) ON public.workspaces TO authenticated;
GRANT UPDATE (name) ON public.workspaces TO authenticated;
CREATE POLICY workspaces_member_read ON public.workspaces FOR SELECT TO authenticated
    USING (public.ytc_has_role(id, 'viewer'));
CREATE POLICY workspaces_self_create ON public.workspaces FOR INSERT TO authenticated
    WITH CHECK (owner_user_id = auth.uid() AND coalesce(auth.jwt() ->> 'ytc_kind', '') <> 'device');
CREATE POLICY workspaces_admin_update ON public.workspaces FOR UPDATE TO authenticated
    USING (public.ytc_has_role(id, 'admin')) WITH CHECK (public.ytc_has_role(id, 'admin'));

-- memberships (writes are API-only)
GRANT SELECT ON public.memberships TO authenticated;
CREATE POLICY memberships_member_read ON public.memberships FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));

-- devices: members see them; admins may relabel or revoke
GRANT SELECT ON public.devices TO authenticated;
GRANT UPDATE (label, revoked_at) ON public.devices TO authenticated;
CREATE POLICY devices_member_read ON public.devices FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));
CREATE POLICY devices_admin_update ON public.devices FOR UPDATE TO authenticated
    USING (public.ytc_has_role(workspace_id, 'admin')) WITH CHECK (public.ytc_has_role(workspace_id, 'admin'));

-- jobs: members read, editors enqueue & cancel, devices observe their own queue (Realtime)
GRANT SELECT ON public.jobs TO authenticated;
GRANT INSERT (workspace_id, device_id, job_type, priority, payload, max_attempts) ON public.jobs TO authenticated;
GRANT UPDATE (cancel_requested) ON public.jobs TO authenticated;
CREATE POLICY jobs_member_read ON public.jobs FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));
CREATE POLICY jobs_device_read ON public.jobs FOR SELECT TO authenticated
    USING (
        (auth.jwt() ->> 'ytc_kind') = 'device'
        AND workspace_id = nullif(auth.jwt() ->> 'workspace_id', '')::uuid
        AND (device_id IS NULL OR device_id = nullif(auth.jwt() ->> 'device_id', '')::uuid)
        AND public.ytc_device_active(nullif(auth.jwt() ->> 'device_id', '')::uuid)
    );
CREATE POLICY jobs_editor_insert ON public.jobs FOR INSERT TO authenticated
    WITH CHECK (public.ytc_has_role(workspace_id, 'editor'));
CREATE POLICY jobs_editor_cancel ON public.jobs FOR UPDATE TO authenticated
    USING (public.ytc_has_role(workspace_id, 'editor'))
    WITH CHECK (public.ytc_has_role(workspace_id, 'editor'));

-- read-only telemetry for members
GRANT SELECT ON public.job_leases, public.job_events, public.previews, public.publish_intents TO authenticated;
CREATE POLICY job_leases_member_read ON public.job_leases FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));
CREATE POLICY job_events_member_read ON public.job_events FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));
CREATE POLICY previews_member_read ON public.previews FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));
CREATE POLICY publish_intents_member_read ON public.publish_intents FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'viewer'));

-- audit trail: admins read; nobody writes from the client side
GRANT SELECT ON public.audit_events TO authenticated;
CREATE POLICY audit_admin_read ON public.audit_events FOR SELECT TO authenticated
    USING (public.ytc_has_role(workspace_id, 'admin'));

-- Function execution: helpers used inside policies stay callable; operational
-- functions are reserved for the API owner role.
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA private FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION public.ytc_reap_expired_leases(uuid) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.ytc_housekeeping() FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.ytc_verify_audit_chain(uuid) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.ytc_has_role(uuid, text) FROM PUBLIC, anon;
REVOKE EXECUTE ON FUNCTION public.ytc_device_active(uuid) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.ytc_has_role(uuid, text) TO authenticated;
GRANT EXECUTE ON FUNCTION public.ytc_device_active(uuid) TO authenticated;

-- -----------------------------------------------------------------------------
-- Supabase integrations (skipped transparently on vanilla PostgreSQL)
-- -----------------------------------------------------------------------------

-- Realtime fast-path: workers receive INSERT/UPDATE events on jobs (<500 ms pickup).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.jobs;
    END IF;
END
$$;

-- Private, size- and type-capped bucket for 720p review proxies.
DO $$
BEGIN
    IF to_regclass('storage.buckets') IS NOT NULL THEN
        INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
        VALUES ('previews', 'previews', false, 2621440, ARRAY['video/mp4', 'image/webp'])
        ON CONFLICT (id) DO UPDATE
            SET public = false,
                file_size_limit = EXCLUDED.file_size_limit,
                allowed_mime_types = EXCLUDED.allowed_mime_types;
    END IF;
END
$$;
