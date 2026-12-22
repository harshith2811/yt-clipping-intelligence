# EdgeRelay: Autonomous Local-First Distributed Compute Plane & Orchestration Relay

> **Official Product Specification & System Architecture**  
> *Coining & Defining the Core Middleman Compute Engine for the Next-Gen Creator Pipeline*

---

## 1. Executive Overview

**EdgeRelay** is an autonomous, local-first distributed compute plane and cloud orchestration relay. It decouples high-compute video/AI rendering from cloud infrastructure by pooling consumer desktop GPUs and laptops on local networks into an on-demand, zero-cloud-cost rendering grid.

EdgeRelay is engineered to act as the universal middleman between **Upstream Intelligence** (e.g., YT Clipper) and **Downstream Distribution** (e.g., OmniPost):

```
┌─────────────────────────┐       ┌─────────────────────────┐       ┌─────────────────────────┐
│       YT CLIPPER        │       │        EDGERELAY        │       │        OMNIPOST         │
│  AI Scout & Intelligence│ ────► │ Distributed GPU Compute │ ────► │ Multi-Platform Publisher│
│ (Hooks, Transcripts)    │       │ (Whisper, ONNX, NVENC)  │       │ (Reels, Shorts, TikTok) │
└─────────────────────────┘       └─────────────────────────┘       └─────────────────────────┘
```

---

## 2. The Core Philosophy

1. **₹0 Cloud Infrastructure Spend**
   The Cloud Control Plane runs strictly within free-tier boundaries (Render Free `<120 MB` RAM, Supabase Free PostgreSQL). No expensive cloud GPUs (\$1–\$3/hr) are ever rented.
2. **1-Click LAN Node Joining**
   Any laptop or desktop PC on Wi-Fi joins the compute cluster in seconds via a single-line PowerShell command:
   ```powershell
   irm http://<edge-relay-host>:8000/join/PAIR-XXXXXX | iex
   ```
3. **Fail-Closed Security & Privacy Invariants**
   - **Zero Token Leakage:** Social OAuth tokens, refresh tokens, and raw multi-gigabyte video files *never leave the local edge machine*.
   - **Mandatory Hash-Bound Approval:** No video can be published without an explicit cryptographic approval record bound to the artifact's SHA-256 checksum.
   - **Anti-SSRF Protection:** Outbound requests are bound to pre-validated IP literals to prevent DNS-rebinding and TOCTOU attacks.

---

## 3. The 3-Tier Pipeline Flow

```mermaid
sequenceDiagram
    autonumber
    participant YTC as YT Clipper (Scout)
    participant Cloud as EdgeRelay Cloud Plane
    participant Node as EdgeRelay Worker (Edge GPU)
    participant User as Reviewer (Mobile / Web)
    participant Omni as OmniPost (Publisher)

    YTC->>Cloud: POST /api/v1/jobs (JobSpec DAG)
    Cloud->>Node: Supabase Realtime WSS / HTTP Sync (Claim Job)
    activate Node
    Note over Node: Faster-Whisper ASR (Isolated Subprocess)<br/>YuNet ONNX Face Tracking (9:16 Reframe)<br/>libass ASS Animated Karaoke Subtitles<br/>FFmpeg NVENC 1080x1920 Master Render
    Node->>Cloud: POST /api/v1/worker/preview-grant
    Node->>Cloud: Upload 720p 1.5MB Micro-Proxy (Direct PUT)
    Node->>Cloud: POST /api/v1/worker/sync (JOB_SUCCEEDED + Artifact SHA-256)
    deactivate Node

    Cloud->>User: Notify Reviewer (Push / Webhook)
    User->>Cloud: POST /api/v1/clips/{id}/approve (Signs Artifact SHA-256)
    
    Cloud->>Node: Sync Loop Receives APPROVED Intent
    Node->>Omni: Handoff Verified 1080p Master + Metadata
    Omni->>Omni: Publish across YouTube, Instagram, TikTok, LinkedIn
```

---

## 4. Package Architecture

EdgeRelay is partitioned into standalone, modular packages that can be plugged into any compute or rendering workflow:

```
packages/
├── ytc_protocol/             # EdgeRelay Wire Protocol & Cryptography
│   ├── worker_protocol.py    # Pydantic v2 schemas: JobSpec, StepSpec, Sync, Claims
│   └── pairing_crypto.py     # Ed25519 signing + X25519-ECDH sealed token delivery
├── ytc_edge/                 # EdgeRelay Worker Daemon Core
│   ├── cli.py                # Command-line interface (`ytc-edge run`, `doctor`, `pair`)
│   ├── db.py                 # SQLite WAL state database with zero-data-loss outbox
│   ├── realtime.py           # Supabase Realtime Phoenix WebSocket client
│   ├── sync.py               # Durable HTTP /worker/sync loop with retained idempotency
│   ├── power.py              # Windows SetThreadExecutionState (0x80000001) kernel lock
│   ├── ssrf.py               # TOCTOU & DNS-rebinding safe HTTP transport
│   └── executor.py           # DAG job executor with checkpoint resumption
└── ytc_backends/             # Pluggable Compute Engines
    ├── ffmpeg/               # NVENC/QSV/AMF/libx264 1-sec test encode probe & rendering
    ├── whisper/              # Subprocess Faster-Whisper with nvidia-smi VRAM release audit
    ├── vision/               # OpenCV YuNet ONNX face detection + EMA 9:16 crop smoothing
    ├── captions/             # libass ASS animated karaoke subtitle generation
    ├── command/              # External CLI runner (DaVinci, Blender, HandBrake)
    ├── http/                 # Remote compute delegation over safe transport
    └── publish/              # Residential uploaders with RECONCILE_REQUIRED guards

cloud_api/                    # EdgeRelay Cloud Control Plane (FastAPI, <120 MB RAM)
frontend/                     # EdgeRelay Next.js Dashboard (output: 'export' for zero-cost static hosting)
```

---

## 5. Quickstart Guide

### 5.1 Starting the Cloud Control Plane
```bash
# Set connection to your Supabase PostgreSQL instance
export DATABASE_URL="postgres://postgres:<password>@db.<ref>.supabase.co:5432/postgres"
export SUPABASE_JWT_SECRET="<your-secret>"

# Run database migrations (001, 002, 003, 004)
python -m cloud_api.migrate

# Start the lightweight FastAPI service
python -m uvicorn cloud_api.app.main:create_app --factory --host 0.0.0.0 --port 8000
```

### 5.2 Connecting an Edge Compute Node
From any Windows laptop or PC on the network:
1. Open PowerShell.
2. Run the dynamic 1-liner served by the cloud:
   ```powershell
   irm http://<cloud-ip>:8000/join/PAIR-XXXXXX | iex
   ```
3. The script automatically:
   - Downloads embeddable Python and verified static FFmpeg with SHA-256 checks.
   - Configures an isolated virtual environment.
   - Probes hardware (CUDA, VRAM, AVX2).
   - Generates an Ed25519 identity key and securely stores the sealed device token in Windows Credential Manager.
   - Registers a background Task Scheduler daemon (`AtStartup` + `AtLogOn`).

### 5.3 Enqueueing a Job
Submit a job specification via the Cloud API:
```bash
curl -X POST http://<cloud-ip>:8000/api/v1/jobs \
  -H "Authorization: Bearer <User-JWT>" \
  -H "Content-Type: application/json" \
  -d '{
    "workspace_id": "00000000-0000-0000-0000-000000000001",
    "job_type": "RENDER",
    "priority": 5,
    "payload": {
      "spec_version": 1,
      "source": {"type": "url", "url": "https://example.com/video.mp4"},
      "steps": [
        {"id": "transcribe", "capability": "asr.whisper.cuda", "depends_on": []},
        {"id": "face_track", "capability": "vision.face.yunet", "depends_on": []},
        {"id": "render_clip", "capability": "render.h264.nvenc", "depends_on": ["transcribe", "face_track"]}
      ]
    }
  }'
```

---

## 6. Verification & Automated Test Suites

EdgeRelay is protected by automated unit, gate, and chaos test suites:

| Test Scope | Target Subsystem | Command | Typical Runtime |
|---|---|---|---|
| **Cloud Plane & Leases** | Postgres RLS, capability routing, audit hash chains | `pytest tests/cloud/ -q` | ~15 seconds |
| **Edge Daemon Core** | SQLite WAL outbox, lease fencing, sync loop | `pytest tests/test_gate2_edge_core.py -q` | ~7 seconds |
| **Media Backends** | YuNet ONNX, ASS karaoke, 720p micro-proxy | `pytest tests/test_gate3_media_backends.py -q` | ~11 seconds |
| **Publishing & Vault** | Mandatory approval, 600k PBKDF2 vault, zero-blind-retry | `pytest tests/test_gate4_publishing.py -q` | ~8 seconds |
| **Chaos & Resilience** | Antivirus file lock retries, SSRF attacks, crash resumption | `pytest tests/test_gate5_chaos.py -q` | ~9 seconds |
| **Full EdgeRelay Suite** | Consolidated gate suite across all 5 phases | `pytest tests/cloud tests/test_gate*.py packages -q` | **~30 seconds** |

---

## 7. The End-to-End Vision

With **EdgeRelay** established as the middleman compute engine:
* **YT Clipper** focuses 100% on discovering viral content, hook extraction, and script intelligence.
* **EdgeRelay** handles heavy GPU rendering, face framing, and subtitle generation using idle laptops with **zero cloud compute fees**.
* **OmniPost** takes the finalized, cryptographic-hash-approved 1080p MP4 master and distributes it across all social channels using residential network bandwidth.
