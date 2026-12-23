-- =============================================================================
-- 002_capabilities.sql — Capability-based routing & CUSTOM jobs (Architecture V3.1)
-- =============================================================================

-- Add capabilities array to devices and required_capabilities to jobs
ALTER TABLE public.devices
    ADD COLUMN IF NOT EXISTS capabilities text[] NOT NULL DEFAULT '{}';

ALTER TABLE public.jobs
    ADD COLUMN IF NOT EXISTS required_capabilities text[] NOT NULL DEFAULT '{}';

-- Extend job_type to allow CUSTOM
ALTER TABLE public.jobs DROP CONSTRAINT IF EXISTS jobs_job_type_check;
ALTER TABLE public.jobs ADD CONSTRAINT jobs_job_type_check
    CHECK (job_type IN ('ANALYZE', 'RENDER', 'GENERATE_PREVIEW', 'PUBLISH', 'RECONCILE', 'CUSTOM'));

-- GIN indexes for capability containment queries (<@)
CREATE INDEX IF NOT EXISTS idx_devices_capabilities
    ON public.devices USING GIN (capabilities);

CREATE INDEX IF NOT EXISTS idx_jobs_required_capabilities
    ON public.jobs USING GIN (required_capabilities);

-- Allow authenticated users to set required_capabilities on insert
GRANT INSERT (required_capabilities) ON public.jobs TO authenticated;
