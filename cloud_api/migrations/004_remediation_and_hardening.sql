-- =============================================================================
-- 004_remediation_and_hardening.sql — System Remediation and Security Hardening
-- =============================================================================

-- 1. Relax event_id CHECK constraint to permit underscores and hyphens in event identifiers
ALTER TABLE public.job_events DROP CONSTRAINT IF EXISTS job_events_event_id_check;
ALTER TABLE public.job_events ADD CONSTRAINT job_events_event_id_check
    CHECK (event_id ~ '^evt_[A-Za-z0-9_-]{8,48}$');

-- 2. Update job priority CHECK constraint to permit priorities 1 through 10
ALTER TABLE public.jobs DROP CONSTRAINT IF EXISTS jobs_priority_check;
ALTER TABLE public.jobs ADD CONSTRAINT jobs_priority_check
    CHECK (priority BETWEEN 1 AND 10);

-- 3. Revoke public/anon/authenticated execution rights from preview pruner function
REVOKE EXECUTE ON FUNCTION public.ytc_prune_expired_previews(integer) FROM PUBLIC, anon, authenticated;

-- 4. Fix pg_cron schedule: point to the valid housekeeping function public.ytc_housekeeping()
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        -- Unschedule broken job if present
        PERFORM cron.unschedule('ytc_preview_retention_hourly')
        WHERE EXISTS (SELECT 1 FROM cron.job WHERE jobname = 'ytc_preview_retention_hourly');

        -- Reschedule with valid function call
        PERFORM cron.schedule('ytc_preview_retention_hourly', '0 * * * *', 'SELECT public.ytc_housekeeping()');
    END IF;
END $$;
