# 09 — Architectural Improvisations & Codebase Bridge Plan (V3.1 Hardened)

## 1. Executive Context

The V3.1 Hardened architecture transforms the theoretical hybrid specification into a **production-ready, zero-headache reality** for **`yt-clipping-intelligence`**. 

This document details the **7 high-impact engineering fixes** and provides a line-by-line bridge to our existing codebase without breaking existing standalone execution.

---

## 2. The 7 Hardened Architectural Improvisations

### 1. Instant Push Dispatcher (<500ms Pickup via Supabase Realtime)
- **Repo Bridge:** `src/yt_clipping/worker/realtime_dispatcher.py` (New module).
- **Behavior:** The edge worker establishes a persistent outbound WebSocket subscription to the `private.jobs` table in Supabase. When a user queues a job on mobile, the WebSocket triggers immediate job claim in **under 500ms**, completely bypassing the 180s polling delay.

### 2. Windows Power & Sleep Governor (`ctypes.windll.kernel32`)
- **Repo Bridge:** `src/yt_clipping/worker/power.py` (New module).
- **Behavior:** Calls `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)` whenever a job is active or queued. Windows keeps CPU/GPU/WiFi at 100% power even with the display turned off.

### 3. Decoupled 3-Domain Hardware Pipelining (2.5x Speedup)
- **Repo Bridge:** `src/yt_clipping/orchestration/pipeline.py`.
- **Behavior:** Separates Network I/O (downloading audio/video), Compute/Tensor (ASR subprocess), and Hardware Encoding (Turing NVENC ASIC). While Job 1 renders on NVENC, Job 2 downloads audio, keeping throughput at peak without exceeding 4 GB VRAM.

### 4. Smart 720p 1.5MB Micro-Proxies + Zero-Bandwidth Transcript Mode
- **Repo Bridge:** `src/yt_clipping/storage/preview_client.py` & `frontend/src/components/studio/phone-player.tsx`.
- **Behavior:** Generates a pin-sharp 720×1280 24fps H.264 CRF 25 proxy (<1.5 MB). If monthly egress approaches 80%, the frontend falls back automatically to interactive vector subtitle scrubbing over a 30 KB WebP poster.

### 5. Self-Healing Windows Task Scheduler Service
- **Repo Bridge:** `scripts/install_windows_service.ps1`.
- **Behavior:** Registers the worker in Windows Task Scheduler ("At system startup" + "Restart on failure every 1 min"). If Windows reboots overnight for an update, the worker restarts immediately and resumes rendering from saved checkpoints.

### 6. Zero-Cost 4-Day Micro-Heartbeat (Supabase Keepalive)
- **Repo Bridge:** `.github/workflows/supabase_keepalive.yml` & `src/yt_clipping/worker/heartbeat.py`.
- **Behavior:** Executes a lightweight query (`SELECT 1 FROM workspaces LIMIT 1;`) every 4 days, permanently preventing Supabase free projects from pausing after 7 days of inactivity.

### 7. AES-256-GCM Portable Social Token Vault
- **Repo Bridge:** `src/yt_clipping/auth/token_vault.py`.
- **Behavior:** Encrypts local OAuth refresh tokens into `data/vaults/social_tokens.vault` using AES-256-GCM locked with a user passphrase. Can be safely synced to Google Drive / OneDrive for instant disaster recovery.

### 8. Zero-Touch 1-Line Web Bootstrapper (`install.ps1`) & Hardware Auto-Doctor
- **Repo Bridge:** `src/yt_clipping/web/static/install.ps1` & `src/yt_clipping/worker/doctor.py`.
- **Behavior:** Cloud serves a single-command installer (`irm https://studio.com/join/CLIP-8492 | iex`). On a fresh laptop with zero tools, it provisions standalone Python, downloads static FFmpeg binaries, probes GPU/VRAM to auto-assign the execution profile (Balanced/Eco), downloads model weights with SHA-256 integrity verification, and pairs cryptographically in under 2 minutes.

---

## 3. Concrete Codebase Bridge Matrix

| Existing Module | Current Status | Architecture V3.1 Upgrade Bridge |
|---|---|---|
| `src/yt_clipping/contracts/models.py` | Rich data contracts (`ClipJob`, `HighlightCandidate`, `RenderProfile`) | Add worker contracts: `WorkerClaimRequest`, `WorkerHeartbeat`, `WorkerProgress`, `WorkerCompletePayload`, `SyncRequest`, `SyncResponse`. |
| `src/yt_clipping/orchestration/job_manager.py` | Single-machine SQLite `render_jobs` table | Add distributed lease fields: `worker_id`, `fence`, `lease_expires_at`. Fix Quirk 1 (server restart lease recovery). |
| `src/yt_clipping/orchestration/pipeline.py` | Monolithic `process_video_multi` | Fix Quirk 2 (deterministic `{video_id}_c{idx}` clip IDs). Add isolated subprocess calls for ASR and VRAM release. Add 3-domain stage pipelining. |
| `src/yt_clipping/web/server.py` | Unified FastAPI studio + local background runner | Add worker API endpoints (`/api/v1/worker/claim`, `/heartbeat`, `/progress`, `/complete`, `/sync`). Expose `X-Worker-Token` auth. |
| `src/yt_clipping/transcription/transcriber.py` | `release_whisper_models()` defined | Integrate with ASR subprocess runner to guarantee 100% CTranslate2 CUDA VRAM reclamation. |
| `src/yt_clipping/rendering/encoder_config.py` | Hardware NVENC & CPU fallback detection | Already production-grade; integrate directly with single-pass vertical crop filtergraph. |
| `src/yt_clipping/publisher/omnipost.py` | Unified social publisher on port 3300 | Fix Quirk 3 (`next.config.mjs` port 3300 standardization). Wrap publishing in two-stage human approval gate. |
| `frontend/next.config.mjs` | SSR config with API rewrites | Add Static Export config (`output: 'export'`) for Render Static Site deployment while keeping rewrites for local dev. |
| `frontend/src/components/studio/phone-player.tsx` | Interactive 9:16 smartphone player | Support remote signed URLs and Fallback Interactive Transcript scrubbing mode. |

---

## 4. Phase-by-Phase Roadmap

```mermaid
gantt
    title V3.1 Hardened Implementation Roadmap
    dateFormat  YYYY-MM-DD
    section Phase 1: Distributed Queue & API
    Worker Schemas & Models          :p1_1, 2026-11-23, 1d
    Atomic Lease Endpoints           :p1_2, after p1_1, 1d
    Dockerfile.cloud Build           :p1_3, after p1_2, 1d
    section Phase 2: Edge Worker Daemon
    Realtime Dispatcher (<500ms)     :p2_1, after p1_3, 1d
    Windows Power & Sleep Lock       :p2_2, after p2_1, 1d
    Subprocess VRAM Safety Gate      :p2_3, after p2_2, 1d
    Deterministic Clip Naming        :p2_4, after p2_3, 1d
    section Phase 3: Preview & Cloud Storage
    720p 1.5MB Micro-Proxy Gen       :p3_1, after p2_4, 1d
    Supabase Storage & 24h Prune     :p3_2, after p3_1, 1d
    PhonePlayer Streaming Connect    :p3_3, after p3_2, 1d
    section Phase 4: Publishing & Approvals
    Two-Stage Human Approval Gate    :p4_1, after p3_3, 1d
    AES-256 Token Vault Backup       :p4_2, after p4_1, 1d
    Residential Dispatch & OmniPost  :p4_3, after p4_2, 1d
    section Phase 5: Verification & Chaos
    Network Dropout & Reboot Tests   :p5_1, after p4_3, 1d
    4-Day Supabase Keepalive Cron    :p5_2, after p5_1, 1d
    Documentation & Runbooks         :p5_3, after p5_2, 1d
```

### Phase Summary:
1. **Phase 1: Distributed Job Queue & Cloud Worker API**
   - Update models with `WorkerClaimRequest`, `WorkerHeartbeat`, `WorkerProgress`, and `WorkerCompletePayload`.
   - Implement row-level lease endpoints in `server.py` and `job_manager.py`.
   - Build ultra-lean `Dockerfile.cloud` (<120 MB RAM).
2. **Phase 2: Edge Worker Daemon Core & Realtime Dispatcher**
   - Build autonomous background daemon with Supabase Realtime WSS (<500ms pickup).
   - Implement Windows Kernel sleep prevention lock (`SetThreadExecutionState`).
   - Implement isolated subprocess ASR for CTranslate2 VRAM safety.
   - Enforce deterministic clip naming (`{video_id}_c{idx}`) and checkpoint resumption.
   - **Open-Source Harvest (Module 13)**: Integrate SupoClip's Discrete Unit ID prompt engine to eliminate LLM timestamp hallucinations.
3. **Phase 3: Crisp 720p Previews, Computer Vision & Karaoke Subtitles**
   - **Open-Source Harvest (Module 13)**: Integrate YuNet ONNX face detector (`face_detection_yunet_2023mar.onnx`) with moving-average bounding box smoothing and velocity damping.
   - **Open-Source Harvest (Module 13)**: Integrate libass ASS karaoke subtitle generator (`captions.py`) with power-word highlighting and font advance metrics.
   - Implement 720p 1.5MB micro-proxy encoder and WebP poster generator.
   - Connect Next.js `PhonePlayer` to stream signed URLs with automated 24h retention.
4. **Phase 4: Two-Stage Lifecycle & Residential Social Publishing**
   - Enforce `REVIEW_REQUIRED` -> `APPROVED` -> `PUBLISHED` lifecycle.
   - Implement AES-256-GCM portable token vault backup.
   - Wire local OmniPost (`:3300`) and YouTube OAuth via residential ISP.
   - Implement `RECONCILE_REQUIRED` zero-blind-retry guard.
5. **Phase 5: Verification, Chaos Testing & Operational Runbooks**
   - Simulate network dropouts, mid-render kills, and Windows Update restarts.
   - Verify 4-day Supabase micro-heartbeat keepalive.
   - Update `.env.example` and `README.md`.
