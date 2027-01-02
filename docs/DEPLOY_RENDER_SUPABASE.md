# ₹0 Deployment Guide: Render Free + Supabase Free

## 1. Create the Supabase project

1. Create a free project at [supabase.com](https://supabase.com).
2. From **Project Settings → API**, note the project URL, the `anon` key (public), the `service_role` key (secret) and the JWT secret.
3. Create your own user under **Authentication → Users**. The studio signs in with email and password.

The migrations create the private `previews` bucket. You don't need to create it by hand.

## 2. Apply the migrations

```bash
pip install -r cloud_api/requirements.txt -e packages/ytc_protocol
export DATABASE_URL="postgresql://postgres:[PASSWORD]@db.[PROJECT-REF].supabase.co:5432/postgres"
python -m cloud_api.migrate
```

Migrations run once each, under an advisory lock. Never edit one that has been applied: the runner refuses to continue if a checksum changes.

Then create your workspace in the Supabase SQL editor. The trigger makes you its owner.

```sql
INSERT INTO public.workspaces (name, owner_user_id)
SELECT 'My Studio', id FROM auth.users WHERE email = 'you@example.com';
```

## 3. Deploy the API to Render

Create a **Web Service** with Environment `Docker`, Dockerfile path `Dockerfile.cloud`, instance type `Free` and health check path `/api/v1/health/ready`.

| Variable | Required | Value |
|---|---|---|
| `DATABASE_URL` | yes | Supabase connection string |
| `PAIRING_CODE_PEPPER` | yes | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `PUBLIC_API_BASE_URL` | yes | `https://<service>.onrender.com` |
| `TRUSTED_PROXY_HOPS` | yes on Render | `1` |
| `SUPABASE_URL` | yes | `https://<project-ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | for previews | without it, previews fail closed with `503` |
| `SUPABASE_JWT_SECRET` | for sign-in and realtime | JWT secret |
| `SUPABASE_ANON_KEY` | for realtime | without it, nodes fall back to polling |
| `CORS_ALLOWED_ORIGINS` | for the studio | `https://<studio>.onrender.com` |

The build fails if any media or ML package reaches the image, or if import memory exceeds 120 MB. It also builds the edge wheels that `/join/{code}` installs.

Equivalent blueprint, kept separate from `render.yaml` because that file still deploys the legacy service:

```yaml
services:
  - type: web
    name: ytc-cloud-api
    runtime: docker
    plan: free
    dockerfilePath: ./Dockerfile.cloud
    dockerContext: .
    healthCheckPath: /api/v1/health/ready
    envVars:
      - { key: TRUSTED_PROXY_HOPS, value: "1" }
      - { key: PAIRING_CODE_PEPPER, generateValue: true }
      - { key: DATABASE_URL, sync: false }
      - { key: PUBLIC_API_BASE_URL, sync: false }
      - { key: SUPABASE_URL, sync: false }
      - { key: SUPABASE_ANON_KEY, sync: false }
      - { key: SUPABASE_SERVICE_ROLE_KEY, sync: false }
      - { key: SUPABASE_JWT_SECRET, sync: false }
      - { key: CORS_ALLOWED_ORIGINS, sync: false }
```

## 4. Deploy the studio

Create a Render **Static Site**: root `frontend`, build `pnpm install && pnpm build`, publish directory `out`. Set these at build time (all are public values):

- `NEXT_PUBLIC_CLOUD_API_URL`
- `NEXT_PUBLIC_SUPABASE_URL`
- `NEXT_PUBLIC_SUPABASE_ANON_KEY`

## 5. Connect a workstation

In the studio open **Compute Nodes → Connect Compute Node** and run the shown command in PowerShell on the workstation. Then store credentials locally. They never leave the machine:

```powershell
ytc-edge secret set youtube_token                 # for destination "default"
ytc-edge secret set instagram_token:<ig user id>
ytc-edge secret set facebook_token:<page id>
ytc-edge secret set GEMINI_API_KEY
```

A YouTube secret may be a bare access token (valid for one hour), or JSON with `refresh_token`, `client_id` and `client_secret`, which is refreshed automatically.

## 6. Keepalive

Supabase Free pauses after 7 idle days. The scheduled keepalive workflow was removed because this repo is run locally without a live cloud deployment; if you deploy to Render + Supabase, add a scheduled ping to `/api/v1/health/ready` (for example, every 4 days with `CLOUD_API_URL` stored in GitHub Actions secrets).
