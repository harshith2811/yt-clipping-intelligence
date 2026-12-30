# Production Operations, Incident Response & Backup Runbook

## 1. Environment & Credential Security

### Required Secrets (Never Commit to Source Control)
- **Web Studio (`yt-clipping-intelligence`)**:
  - `ENVIRONMENT=production` (enforces fail-closed auth: returns `503` if `WEB_STUDIO_API_KEY` is missing)
  - `WEB_STUDIO_API_KEY` (passed by clients via `X-API-Key` or `Authorization: Bearer <token>`)
  - `CORS_ALLOWED_ORIGINS` (comma-separated explicit HTTPS/local origins; wildcard `*` is forbidden)
  - `COMPLIANCE_PROFILE` (`REVIEW_REQUIRED`, `STRICT_LICENSED`, or `COMMENTARY_REVIEW`)
  - `LEGAL_OFFICER` (`true` by default; boolean switch checked via `is_legal_officer_enabled()` / `legal_officer_enabled()` in Python and `isLegalOfficerEnabled()` in OmniPost. When `false`, copyright/rights/creator/attribution/audio-risk/commentary gates are bypassed and logged honestly as `LEGAL_OFFICER_BYPASS` in `rights_audit_log` / `'UNVERIFIED_BYPASS'` in OmniPost without fabricating `VERIFIED` status, while technical security and reliability guards—`X-API-Key` auth, SSRF validation, SHA-256 verification, FFmpeg QA, `OUTCOME_UNKNOWN` replay protection, and disk-space checks—remain active)
  - `GEMINI_API_KEY` & `GEMINI_MODEL` (transmitted exclusively via HTTP header `x-goog-api-key`; never placed in query parameters or error telemetry)
  - `YOUTUBE_API_KEY`
- **OmniPost (`omnipost/web`)**:
  - `NODE_ENV=production`
  - `AUTOMATION_SECRET_KEY` (required for `/api/v2/ingest`, `/api/v2/rights/revoke`, `/api/v2/health/ops`, and `/api/v1/*`)
  - `CHAMBERS_ADMIN_SECRET_KEY` (privileged admin/vault role; distinct from `AUTOMATION_SECRET_KEY`)
  - `OMNIPOST_REQUIRE_RIGHTS_MANIFEST=true` (enforces rights verification across legacy v1/webhook publish routes)
  - `LEGAL_OFFICER` (`true` by default; must match Python setting when bypassing legal/rights checks across both services)

---

## 2. Operational Health & Monitoring Endpoints

- **YouTube Clipping Studio Health**:
  - `GET /api/v1/ops/health` (authenticated via `X-API-Key`): returns SQLite connection status, active/failed jobs, pending rights reviews, and environment/compliance profile metadata (all secrets masked).
- **OmniPost Operational Health**:
  - `GET /api/v2/health/ops` (authenticated via `x-api-key`): returns DB backend status, post counts, active revocations (`revokedCount`), staging directory count, and channel configuration inventory.
- **Gemini Usage & Rate-Limit Telemetry**:
  - Recorded in SQLite table `gemini_usage_log` (`capability`, `model`, `prompt_version`, `status`, `latency_ms`, `input_tokens`, `output_tokens`, `error_type`, `created_at`).

---

## 3. Rights Revocation & Takedown Incident Procedure

When a rights holder revokes permission, modifies a Creative Commons license, or submits a notice:

1. **Immediate Ledger Revocation (Python Engine)**:
   - Call `POST /api/v1/rights/revoke` with `{ "video_id": "<VIDEO_ID>", "reason": "<TICKET_OR_NOTICE_REF>", "actor": "<OPERATOR>" }` (or CLI `rights revoke`).
   - Optionally revoke the creator channel policy via `POST /api/v1/creators/revoke`.
   - `LocalRightsPolicy.revoke_rights()` records an immutable append-only row in `rights_audit_log`, transitions `rights_ledger.status` to `REVOKED`, logs affected assets in `revocation_impacts`, and prevents pipeline resumption (`reconcile_job_checkpoints`), rendering, `OmniPostPublisher.publish`, `DualModeAutopostPublisher.publish_clip`, and `retry_failed_job` from proceeding.
2. **Downstream OmniPost Propagation**:
   - Call `POST /api/v2/rights/revoke` on OmniPost (`x-api-key` required) with `{ "video_id": "<VIDEO_ID>", "reason": "<NOTICE_REF>" }`.
   - Marks matching calendar records as `Rights Revoked` (`REVOKED`), invalidates cached idempotent `/api/v2/ingest` replays, and blocks `advanceCalendarEntry` / `POST /api/posts/:contentId/publish` / `POST /api/publish/batch` with HTTP `403`.
3. **Audit Inspection**:
   - Query `GET /api/v1/rights/audit` or CLI `rights audit` to verify chronological status transitions and actor attribution.

---

## 4. Handling `OUTCOME_UNKNOWN` Publication States

If a delivery attempt to OmniPost times out or fails with HTTP `502`/`503`/`504`, `OmniPostPublisher` transitions the receipt in `publishing_receipts` to `OUTCOME_UNKNOWN` with `reconciliation_required: true`.

- **Never automatically retry `OUTCOME_UNKNOWN` receipts** (`retry_failed_job` enforces a hard `PermissionError` guard).
- **Operator Reconciliation Steps**:
  1. Check OmniPost post status via `GET /api/webhook/status/:contentId` or dashboard calendar.
  2. Check target platform state (`platformStatuses` per channel).
  3. Only if confirmed absent on OmniPost and target channels, AND after re-verifying fresh `rights_ledger` status, issue a new supervised publication with a fresh review sign-off.

---

## 5. Backup & Restore Procedures

### What to back up
All paths are under `DATA_DIR` (default `data/`).

1. **`jobs.db`** (plus `-wal` / `-shm` while running): the main SQLite database. Jobs, render jobs, batch sessions, tenants and quotas, the rights ledger and audit log, creator and channel registries, asset manifests, publishing receipts, the webhook dead-letter queue and Gemini usage.
2. **`projects/`**: one folder per source video, with each clip's MP4, poster and JSON sidecar. The studio library is built from these sidecars.
3. **`rendered_clips/`**: rendered outputs and their sidecars.
4. **`studio_settings.json`**: the studio's saved render defaults.
5. Smaller SQLite files: `trends_cache.db` (can be rebuilt), `dashboard.db` (batch queue), `rights_ledger.db`.

Source downloads (`assets/`), `transcripts/`, `heatmaps/`, `cache/` and `temp/` can be re-created and need no backup.

### Online backup (no downtime)
Use SQLite's online backup API rather than a file copy while the server is writing:
```powershell
New-Item -ItemType Directory -Force backups | Out-Null
python -c "import sqlite3; src=sqlite3.connect('data/jobs.db'); dst=sqlite3.connect('backups/jobs.backup.db'); src.backup(dst); dst.close(); src.close()"
```
Then archive `backups/jobs.backup.db`, `data/projects/`, `data/rendered_clips/` and `data/studio_settings.json` off the machine, daily and before upgrades.

### Restore drill
1. Stop the studio server and any worker so WAL checkpoints flush.
2. Restore `jobs.db` (delete stale `-wal` / `-shm` files when restoring a `sqlite3.backup()` snapshot) and the media folders.
3. Check integrity:
   ```powershell
   python -c "import sqlite3; c=sqlite3.connect('data/jobs.db'); print(c.execute('PRAGMA integrity_check').fetchone())"
   ```
4. Start the server and check that `GET /api/v1/health` and `GET /api/v1/ops/health` (needs the studio key) return `200` with the expected job counts, and that `GET /api/v1/clips` lists your clips. On OmniPost, check `GET /api/v2/health/ops` before re-enabling publishing.
