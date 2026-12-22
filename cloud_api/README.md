# Cloud Control Plane

A lean FastAPI service for Render Free. It coordinates edge workstations through Supabase PostgreSQL. It never touches media.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/devices/pair/start` | Supabase user JWT (owner/admin) | Issue a single-use `PAIR-XXXXXX` code (15-min TTL) |
| `POST` | `/api/v1/worker/pair` | Pairing code + Ed25519 signature | Register device; returns token sealed to the device's X25519 key |
| `POST` | `/api/v1/worker/sync` | `X-Worker-Token` + `Idempotency-Key` | Heartbeat, fenced events, lease renewal, job claims |
| `POST` | `/api/v1/worker/preview-grant` | `X-Worker-Token` + `Idempotency-Key` | Signed Supabase upload URL for one 720p proxy / WebP poster |
| `POST` | `/api/v1/worker/preview-complete` | `X-Worker-Token` | Mark a preview uploaded, after checking its size in storage |
| `GET` | `/api/v1/workspaces` | user JWT | Workspaces and role |
| `GET` | `/api/v1/devices` | user JWT | Devices and reported hardware |
| `POST`, `GET` | `/api/v1/jobs` | user JWT (create: editor+) | Create a JobSpec job / list jobs |
| `POST` | `/api/v1/jobs/{id}/cancel` | user JWT (editor+) | Queued jobs cancel at once; leased jobs stop when the edge acknowledges |
| `POST` | `/api/v1/clips/{id}/intents` | user JWT (editor+) | Create a `REVIEW_REQUIRED` publish intent |
| `POST` | `/api/v1/clips/{id}/approve` | user JWT (editor+) | Approve one intent, bound to artifact and metadata SHA-256 |
| `POST` | `/api/v1/clips/{id}/resolve` | user JWT (editor+) | Record a human decision for `RECONCILE_REQUIRED` |
| `GET` | `/api/v1/clips` | user JWT | Rendered clips of a workspace with their live intents; `?workspace_id=&limit=` |
| `GET` | `/api/v1/clips/intents` | user JWT | Review queue: intents with metadata, its hash and the rendered artifacts; `?workspace_id=&state=&limit=` |
| `POST` | `/api/v1/clips/{id}/cancel` | user JWT (editor+) | Reject an intent that is `REVIEW_REQUIRED` or `APPROVED` |
| `GET` | `/api/v1/clips/{id}/preview` | user JWT | 10-minute signed read URLs for the newest live preview video and poster; `?workspace_id=` |
| `GET` | `/join/{code}`, `/dist/{file}` | none (rate limited) | Windows installer and its hash-pinned payload |
| `GET` | `/api/v1/health`, `/api/v1/health/ready` | none | Liveness / DB readiness |

Wire contracts and envelope crypto: `packages/ytc_protocol`.

Whichever way a job is inserted (API or Supabase), triggers derive its required capabilities from its steps, reject credentials in the payload, normalize server-owned columns and enforce workspace quotas.

Publish intents are granted to a worker only inside a fenced claim, and only if approved. A lease that ends mid-publish moves the intent to `RECONCILE_REQUIRED`; nothing is retried automatically.

## Configuration

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | Supabase Postgres connection string (pooler OK; statement cache is disabled) |
| `PAIRING_CODE_PEPPER` | yes | ≥32 random bytes; pairing codes are stored only as HMAC-SHA256 |
| `PUBLIC_API_BASE_URL` | yes | `https://…` in production |
| `SUPABASE_URL` | for storage/realtime | `https://<ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | for previews | Without it, preview grants fail closed with `503` |
| `SUPABASE_JWT_SECRET` | for realtime + HS256 user tokens | Legacy JWT secret; without it, workers fall back to HTTPS polling |
| `SUPABASE_ANON_KEY` | for realtime | Public key sent to workers with the Realtime grant |
| `YTC_DIST_DIR` | no | Installer payload, default `/app/dist`. Without it `/join` returns 503 |
| `CORS_ALLOWED_ORIGINS` | no | Comma-separated explicit origins (no `*`) |
| `TRUSTED_PROXY_HOPS` | no | `1` on Render |
| `RUN_MIGRATIONS_ON_START` | no | `1` to apply migrations before the server starts |

## Deploy

1. Apply the schema: `DATABASE_URL=… python -m cloud_api.migrate` (forward-only, checksum-verified).
2. Build: `docker build -f Dockerfile.cloud -t ytc-cloud-api .` The build fails if any media/ML package appears or if import RSS exceeds 120 MB.
3. On Render, create a Docker web service with `dockerfilePath: ./Dockerfile.cloud` and `healthCheckPath: /api/v1/health/ready`.

## Tests

`python -m pytest -o addopts= tests/cloud` runs against a real `postgres:15-alpine` container through Docker, or against `YTC_TEST_DATABASE_URL`. `tests/cloud/supabase_shim.sql` supplies the Supabase built-ins (`auth.uid()`, `auth.jwt()`, roles).
