-- =============================================================================
-- 005_publish_lifecycle_and_audit_fixes.sql
--
--  1. Credentials can never be stored in jobs.payload, whoever inserts the row.
--  2. required_capabilities always covers every step of the payload.
--  3. Publish intents: bound to the job that is publishing them; a lease that ends
--     without a definite outcome forces RECONCILE_REQUIRED (Invariant 7).
--  4. The broken preview pruner is removed; the API deletes the storage object
--     first and only then marks the row DELETED.
-- =============================================================================

-- 1. Credential firewall -------------------------------------------------------

CREATE OR REPLACE FUNCTION private.payload_has_credentials(payload jsonb)
RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path = ''
AS $$
    -- jsonb's text form renders keys as  "key":  and escapes quotes inside string
    -- values, so this matches real object keys only, at any depth.
    SELECT payload::text ~* '"([^"\\]*[_-])?(token|password|passwd|secret|api[_-]?key|apikey|credentials?|authorization|cookie)"\s*:'
        OR payload::text ~ '(ya29\.[A-Za-z0-9_-]{10,}|1//0[A-Za-z0-9_-]{20,}|EAA[A-Za-z0-9]{30,}|IGQ[A-Za-z0-9_-]{30,})'
$$;

-- 2. Job insert guard ----------------------------------------------------------

CREATE OR REPLACE FUNCTION private.jobs_guard_payload()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    step_caps text[];
BEGIN
    IF private.payload_has_credentials(NEW.payload) THEN
        RAISE EXCEPTION 'CREDENTIAL_IN_PAYLOAD: job payloads must not contain credentials' USING ERRCODE = 'YC422';
    END IF;

    IF jsonb_typeof(NEW.payload -> 'steps') = 'array' THEN
        SELECT array_agg(DISTINCT step ->> 'capability') INTO step_caps
        FROM jsonb_array_elements(NEW.payload -> 'steps') AS step
        WHERE jsonb_typeof(step) = 'object' AND jsonb_typeof(step -> 'capability') = 'string';
        SELECT coalesce(array_agg(DISTINCT cap ORDER BY cap), '{}') INTO NEW.required_capabilities
        FROM unnest(NEW.required_capabilities || coalesce(step_caps, '{}')) AS cap;
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS jobs_payload_guard ON public.jobs;
CREATE TRIGGER jobs_payload_guard BEFORE INSERT ON public.jobs
    FOR EACH ROW EXECUTE FUNCTION private.jobs_guard_payload();

-- 3. Publish intents -----------------------------------------------------------

ALTER TABLE public.publish_intents
    ADD COLUMN IF NOT EXISTS metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS active_job_id uuid REFERENCES public.jobs (id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_publish_intents_active_job
    ON public.publish_intents (active_job_id) WHERE active_job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_publish_intents_clip ON public.publish_intents (workspace_id, clip_id);

-- At most one live intent per clip and destination.
CREATE UNIQUE INDEX IF NOT EXISTS uq_publish_intents_live
    ON public.publish_intents (workspace_id, clip_id, platform, destination_ref)
    WHERE state NOT IN ('FAILED', 'CANCELED');

-- Legal transitions only. PUBLISHED is final; RECONCILE_REQUIRED cannot be silently reset.
CREATE OR REPLACE FUNCTION private.publish_intents_guard()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    IF NEW.state <> OLD.state AND NOT (
           (OLD.state = 'REVIEW_REQUIRED'    AND NEW.state IN ('APPROVED', 'CANCELED'))
        OR (OLD.state = 'APPROVED'           AND NEW.state IN ('PUBLISHING', 'REVIEW_REQUIRED', 'CANCELED'))
        OR (OLD.state = 'PUBLISHING'         AND NEW.state IN ('PUBLISHED', 'APPROVED', 'FAILED', 'RECONCILE_REQUIRED'))
        OR (OLD.state = 'RECONCILE_REQUIRED' AND NEW.state IN ('PUBLISHED', 'APPROVED', 'FAILED'))
    ) THEN
        RAISE EXCEPTION 'illegal publish intent transition % -> %', OLD.state, NEW.state USING ERRCODE = 'YC409';
    END IF;
    -- The approval binding is immutable once publishing has begun.
    IF OLD.state IN ('PUBLISHING', 'PUBLISHED', 'RECONCILE_REQUIRED')
       AND (NEW.artifact_sha256, NEW.metadata_hash, NEW.approved_by, NEW.approved_at)
           IS DISTINCT FROM (OLD.artifact_sha256, OLD.metadata_hash, OLD.approved_by, OLD.approved_at)
       AND NEW.approved_by IS NOT NULL THEN
        RAISE EXCEPTION 'approval is immutable after publishing starts' USING ERRCODE = 'YC409';
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS publish_intents_transition ON public.publish_intents;
CREATE TRIGGER publish_intents_transition BEFORE UPDATE ON public.publish_intents
    FOR EACH ROW EXECUTE FUNCTION private.publish_intents_guard();

-- A lease that ends (success, failure, block, cancel, expiry) while an intent is still
-- PUBLISHING means nobody reported a definite outcome: the post may already be live.
CREATE OR REPLACE FUNCTION private.jobs_orphaned_publishes()
RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    UPDATE public.publish_intents
    SET state = 'RECONCILE_REQUIRED',
        last_error = jsonb_build_object('code', 'OUTCOME_UNKNOWN',
                                        'message', 'The publishing lease ended without a definite outcome',
                                        'job_id', NEW.id, 'fence', OLD.fence_seq)
    WHERE active_job_id = NEW.id AND state = 'PUBLISHING';
    RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS jobs_orphaned_publish_guard ON public.jobs;
CREATE TRIGGER jobs_orphaned_publish_guard AFTER UPDATE OF state ON public.jobs
    FOR EACH ROW
    WHEN (OLD.state IN ('LEASED', 'RUNNING') AND NEW.state NOT IN ('LEASED', 'RUNNING'))
    EXECUTE FUNCTION private.jobs_orphaned_publishes();

-- 4. Preview pruning -----------------------------------------------------------

DROP FUNCTION IF EXISTS public.ytc_prune_expired_previews(integer);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        PERFORM cron.unschedule(jobname) FROM cron.job WHERE jobname = 'ytc_preview_retention_hourly';
        PERFORM cron.schedule('ytc_preview_retention_hourly', '0 * * * *', 'SELECT public.ytc_housekeeping()');
    END IF;
END
$$;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA private FROM PUBLIC;
