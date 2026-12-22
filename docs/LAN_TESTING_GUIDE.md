# LAN testing: connect a second machine as an edge node

Run the cloud API on one machine and pair another Windows PC, or a Linux/WSL container, on the same network.

> **Use a network you trust.** On a LAN the API is usually plain `http://`. The pairing token is sealed to the device, but later `X-Worker-Token` headers and user JWTs are readable by anyone who can sniff the network. Production refuses non-HTTPS URLs; `ENVIRONMENT=development` turns that check off.

## 1. Start the API on the host

Use the Docker image. It contains the installer payload (wheels and dependency lock); running `uvicorn` from a source checkout serves everything except `/join`, which returns `503 INSTALLER_UNAVAILABLE`.

```powershell
ipconfig | Select-String "IPv4 Address"        # for example 192.168.1.150
docker build -f Dockerfile.cloud -t ytc-cloud-api .
docker run --rm -p 8000:8000 -e PORT=8000 `
  -e ENVIRONMENT=development -e RUN_MIGRATIONS_ON_START=1 `
  -e DATABASE_URL="postgresql://..." `
  -e PAIRING_CODE_PEPPER="<at least 32 random bytes>" `
  -e PUBLIC_API_BASE_URL="http://192.168.1.150:8000" `
  -e SUPABASE_URL="https://<ref>.supabase.co" -e SUPABASE_JWT_SECRET="<secret>" `
  ytc-cloud-api
```

The database must have the Supabase `auth` schema. Allow inbound TCP 8000 in Windows Firewall on your **Private** profile only:

```powershell
New-NetFirewallRule -DisplayName "YTC Cloud API" -Direction Inbound -LocalPort 8000 -Protocol TCP -Action Allow -Profile Private
```

## 2. Get a pairing code

In the studio: **Compute Nodes → Connect Compute Node**. Or with an owner/admin user JWT:

```bash
curl -X POST http://localhost:8000/api/v1/devices/pair/start -H "Authorization: Bearer <USER_JWT>" \
  -H "Content-Type: application/json" -d '{"workspace_id": "<WORKSPACE_UUID>"}'
# {"pairing_code": "PAIR-WXYZ78", "expires_at": "...", "api_base_url": "http://192.168.1.150:8000"}
```

`workspace_id` may be omitted if you administer exactly one workspace. A code works once and lasts 15 minutes.

## 3. Pair the second machine

**Windows** (the one-line installer is Windows-only):

```powershell
irm http://192.168.1.150:8000/join/PAIR-WXYZ78 | iex
```

It installs into `%LOCALAPPDATA%\YTClipper`, downloads a pinned Python 3.11.9 and FFmpeg 7.1, installs hash-locked packages, runs the hardware check, pairs, and registers the `YTClipperEdgeWorker` scheduled task. A checksum mismatch or failing command stops it. Started from an elevated shell it also registers a start-at-boot trigger; otherwise it starts at logon.

**Linux / WSL2 / Docker**, from a checkout on the second machine:

```bash
cd docker/edge_node
export CLOUD_API_URL="http://192.168.1.150:8000" PAIRING_CODE="PAIR-WXYZ78"
docker compose up --build -d && docker compose logs -f
```

## 4. Run a job

Use **Job Queue → Enqueue Custom Job** in the studio, or post a JobSpec:

```bash
curl -X POST http://localhost:8000/api/v1/jobs -H "Authorization: Bearer <USER_JWT>" -H "Content-Type: application/json" -d '{
  "workspace_id": "<WORKSPACE_UUID>",
  "payload": {
    "spec_version": 1,
    "source": {"kind": "url", "uri": "https://example.com/interview.mp4"},
    "steps": [
      {"id": "probe", "capability": "media.probe", "inputs": {"video_path": "@source"}},
      {"id": "render", "capability": "render.h264.libx264", "depends_on": ["probe"],
       "inputs": {"video_path": "@source", "duration_s": 60}, "timeout_s": 3600}
    ]
  }
}'
```

Required capabilities are derived from the steps. Source URLs that resolve to private or loopback addresses are refused, so host the test video publicly or place it on the edge machine.

The node claims the job on its next sync (or immediately, if Realtime is configured), downloads and renders locally, and reports progress. The source and full-resolution render stay on the node. Only a 720p preview can be uploaded, and only if the job has a preview step and Supabase storage is configured.

Edge log: `%LOCALAPPDATA%\YTClipper\data\edge.log` on Windows, `docker compose logs` in Docker.
