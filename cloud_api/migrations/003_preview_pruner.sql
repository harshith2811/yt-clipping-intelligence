-- =============================================================================
-- 003_preview_pruner.sql — Preview pruner & retention cleanup (Architecture V3.1)
-- =============================================================================

CREATE OR REPLACE FUNCTION public.ytc_prune_expired_previews(batch_size integer DEFAULT 100)
RETURNS TABLE (
    preview_id uuid,
    object_path text
)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    RETURN QUERY
    WITH expired AS (
        SELECT id, object_path
        FROM public.previews
        WHERE status = 'EXPIRED'
        ORDER BY retention_expires_at ASC
        LIMIT batch_size
        FOR UPDATE SKIP LOCKED
    )
    UPDATE public.previews p
    SET status = 'DELETED'
    FROM expired e
    WHERE p.id = e.id
    RETURNING p.id, p.object_path;
END;
$$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        PERFORM cron.schedule('ytc_preview_retention_hourly', '0 * * * *', 'SELECT public.ytc_reap_housekeeping()');
    END IF;
END $$;
