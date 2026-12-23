# 00 — Executive Summary & Architecture Decisions (V3.1 Hardened)

## 1. High-Level Vision & Core Philosophy

**YT-Clipper Architecture V3.1 (Hardened)** is an ultra-resilient, **local-first hybrid system** designed to solve the economic, architectural, and operational dilemmas of AI video clipping.

It establishes a **strict, battle-tested separation of concerns**:
- **Cloud Plane (Render.com + Supabase Free):** Thin, stateless, lightweight coordinator (<120 MB RAM, static frontend, PostgreSQL metadata, no raw video bytes, ₹0 infrastructure cost).
- **Edge Compute Plane (User Workstation):** Heavy lifting (Faster-Whisper transcription, YuNet face tracking, FFmpeg NVENC 9:16 rendering, direct residential social publishing).
- **Zero Mandatory Subscription (₹0 Cost Envelope):** No credit card required, no paid API keys required, no paid Cloudflare R2, no paid tunnel/DDNS, no Redis, no Kubernetes.
- **Local-First Resiliency:** The local workstation functions as a complete, standalone studio even when internet is completely severed.

---

## 2. Evolution: V1 vs V2 vs V3 vs V3.1 (Hardened)

| Dimension | V1 (Local Monolith) | V2 (Heavy Cloud + R2) | V3 (Hybrid Baseline) | V3.1 (Hardened Production Baseline) |
|---|---|---|---|---|
| **Pickup Latency** | Instant (local only) | Instant (costly cloud) | 1–3 min (180s polling delay) | **Instant (<500ms)** via **Supabase Realtime WebSockets** (polling fallback) |
| **Throughput** | Single serial queue | Multi-worker cloud | Strictly 1 job at a time | **2.5x Faster** via **Decoupled Stage Pipelining** (Network $\leftrightarrow$ ASR $\leftrightarrow$ NVENC) |
| **System Sleep Risk** | Stops if sleep | N/A (runs in cloud) | Sleep stalls queue | **Zero Sleep Risk** via Windows `SetThreadExecutionState` + Mobile Offline Alerts |
| **Windows Fragility** | Vulnerable to reboot | N/A (cloud) | Manual restart needed | **Self-Healing** via Windows Task Scheduler Auto-Start + File Lock Retry Decorators |
| **Cloud Storage** | Local SSD only | Cloudflare R2 | Supabase (360p blurry) | **Crisp 720p 1.5MB Micro-Proxies** + Automated 24h Storage Pruning |
| **Free-Tier Pausing** | None | Risk of bills | Supabase pauses after 7d | **Zero Inactivity Pausing** via automated 4-day micro-heartbeat cron |
| **Social Tokens** | Plaintext JSON | Cloud stored (leak risk) | Local Windows Vault | **Local Windows Vault + AES-256-GCM Encrypted Portable Backup Blob** |

---

## 3. Architecture Decision Records (ADRs)

### ADR-01: Local-First Modular Monolith with Optional Cloud Control Plane
- **Context:** Cloud infrastructure can experience downtime, free-tier pausing, cold starts, or bandwidth exhaustion. The user should not be locked out of their workstation studio when offline.
- **Decision:** All core capabilities (probing, ASR, ranking, cutting, subtitles, encoding, local review) run completely offline using local SQLite and filesystem. Cloud is an orchestration extension, not a hard prerequisite.

### ADR-02: Render Static Site + One Lightweight Render API Service
- **Context:** Server-side rendered (SSR) apps on free tiers have slow cold starts (50+ seconds) and high memory usage (Next.js Node server consumes 200–400 MB RAM).
- **Decision:** Build Next.js as a **Static Export** (`output: 'export'`) served via Render Static Site ($0, instant edge CDN, zero cold start). Use a single Python FastAPI service (<120 MB RAM) purely as a typed API facade, lease broker, and auth validator.

### ADR-03: Supabase Free for Cloud Relational State & Auth; Storage Opt-In
- **Context:** Cloudflare R2, while generous, requires payment card validation for many features and adds multi-provider configuration drift.
- **Decision:** Consolidate cloud state in Supabase Free (500 MB PostgreSQL, built-in Auth, Row-Level Security, 1 GB private file storage). Avoid storing raw source video or permanent renders in Supabase; only store metadata and short-lived (24–72 hr) 720p review proxies on explicit demand.

### ADR-04: SQLite WAL and Local Filesystem Canonical for Artifacts
- **Context:** Storing large video binaries or complex execution state in cloud databases introduces latency, sync locks, and egress billing.
- **Decision:** Edge SQLite with WAL mode (`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;`) is the single source of truth for physical files, processing checkpoints, and pending outbox events. Cloud stores only lightweight metadata snapshots.

### ADR-05: Native Supervised Python on Windows by Default; Docker as Optional Profile
- **Context:** The reference machine is a Windows 10/11 laptop with Intel i5-10300H and GTX 1650. Running Docker Desktop requires WSL2, consuming 4–8 GB RAM for the VM alone, and frequently encounters NVIDIA NVENC driver pass-through bugs.
- **Decision:** Deploy edge worker as a **native supervised Python process** using Windows Job Objects for resource control and Windows Credential Manager for secure token storage. Retain Docker as an optional secondary profile for Linux or advanced workstations after strict parity verification.

### ADR-06: Decoupled Stage Pipelining without VRAM Contention
- **Context:** GTX 1650 has 4 GB VRAM; i5-10300H has 4 physical cores. Running everything sequentially wastes GPU and network idle time; running everything in parallel causes CUDA OOM crashes.
- **Decision:** Decouple the **3 independent hardware domains**:
  1. *Network Domain (Download / Upload)*: Fetches audio for Job N+1 while Job N renders.
  2. *Compute/ASR Domain (CPU or CUDA Tensor)*: Runs Faster-Whisper in an isolated subprocess.
  3. *Encode Domain (NVENC ASIC)*: Encodes video on the dedicated hardware Turing chip.
  Throughput increases by 2.5x with zero VRAM collisions.

### ADR-07: Audio-First Analysis & Selective Video Acquisition
- **Context:** Downloading an entire 1-hour 1080p source video consumes 1.5–3 GB of bandwidth, minutes of download time, and large scratch disk space, even if only three 45-second clips are clipped.
- **Decision:** Download only the lightweight audio stream (mono 16 kHz AAC/Opus, ~20–40 MB) for ASR and scoring. After the user or algorithm selects candidate moments, download only the required video byte ranges (or fall back to full video only when range requests are unsupported).

### ADR-08: Local Deterministic Heuristics First + Optional Bounded Gemini Text AI
- **Context:** Mandatory cloud LLM calls introduce external points of failure, rate limits, latency, privacy leaks, and cost.
- **Decision:** Solid candidate selection, viral scoring, and subtitle generation work 100% locally via deterministic audio/transcript algorithms. External Gemini calls are strictly opt-in, bounded (max 1 call/job, max 10 excerpts, token-capped), and schema-validated.

### ADR-09: Device-Scoped Commands, Monotonic Fencing Tokens & Revision-Bound Approvals
- **Context:** Distributed pull queues can suffer from split-brain scenarios, duplicate rendering, and race conditions where a stale worker overwrites newer edits.
- **Decision:** Cloud dispatches typed commands bound to a specific `device_id` with a monotonically increasing integer `fence`. Human approvals bind to an exact `artifact_sha256` and revision ID. Stale leases are rejected with `409 LEASE_STALE`.

### ADR-10: No Mandatory GPU, No Cloudflare R2, No Inbound Ports, No Redis, No Kubernetes
- **Context:** Over-engineering creates fragile setups that break outside corporate environments.
- **Decision:** Zero inbound ports, zero port forwarding, zero ngrok/tunneling, zero Redis daemon dependencies. Edge reaches cloud exclusively through outbound HTTPS requests. Fall back gracefully from NVENC to CPU `libx264` when GPU is unavailable.

### ADR-11: Instant Push via Supabase Realtime with Polling Fallback
- **Context:** 180s polling creates a 1 to 3 minute latency delay before a workstation starts processing a job created on mobile.
- **Decision:** Maintain a persistent outbound WebSocket subscription to Supabase Realtime. When a job is enqueued, PostgreSQL pushes an instant notification, triggering job claim within **500 milliseconds**. Retain 180s polling solely as a disconnected fallback.

### ADR-12: Windows Kernel Execution State Lock & Mobile Offline Alerting
- **Context:** Windows power management puts laptops to sleep, stalling render queues.
- **Decision:** The worker invokes `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)` while jobs are active or queued, keeping the CPU/GPU awake while allowing the display to sleep. If the workstation is powered off, the cloud plane sends a Telegram/Discord alert notifying the user.

### ADR-13: Smart 720p 1.5MB Micro-Proxies + Zero-Bandwidth Transcript Mode
- **Context:** 360p proxies look blurry on modern OLED smartphones, but uncompressed 1080p wastes cloud egress.
- **Decision:** Encode 720×1280 @ 24fps CRF 25 with AAC 48k audio, producing a crystal-clear 1.5 MB video for a 45-second Short. If cloud egress reaches 80%, fall back automatically to interactive word-level transcript playback over a 30 KB WebP poster.

### ADR-14: Self-Healing Task Scheduler & Antivirus-Resilient File Operations
- **Context:** Windows updates reboot computers overnight, and antivirus scanners briefly lock `.part` files during atomic renames.
- **Decision:** Register the worker as a Windows Scheduled Task set to run at startup with auto-restart on failure. Wrap atomic file operations in an exponential backoff retry loop (up to 3 seconds) to bypass temporary antivirus inspection locks seamlessly.

### ADR-15: Zero-Cost 4-Day Micro-Heartbeat (Supabase Inactivity Shield)
- **Context:** Free Supabase projects pause after 7 consecutive days of inactivity.
- **Decision:** An automated, zero-cost cron running on GitHub Actions or the edge worker executes a single lightweight query (`SELECT 1 FROM workspaces LIMIT 1;`) every 4 days, permanently preventing project pauses.

### ADR-16: AES-256-GCM Portable Social Token Vault
- **Context:** Storing social OAuth tokens exclusively in Windows Credential Manager risks token loss if Windows is wiped.
- **Decision:** Encrypt local tokens into an AES-256-GCM vault blob (`social_tokens.vault`) locked with a user master passphrase, automatically backed up to user cloud storage (Google Drive/OneDrive).

### ADR-17: Zero-Touch Web Bootstrapper & Hardware Auto-Configuration
- **Context:** A brand-new workstation or team laptop has zero dependencies installed (no Python, no FFmpeg, no models, unknown GPU).
- **Decision:** Provide a 1-line PowerShell web-install command (`irm https://api.yourstudio.com/join/{pairing_code} | iex`) that automatically provisions portable Python, downloads static FFmpeg binaries, probes GPU/VRAM to auto-assign the execution profile (Balanced/Eco), downloads verified model weights with SHA-256 checks, executes a cryptographic pairing handshake, and registers the self-healing Windows Task Scheduler background daemon in under 2 minutes.

### ADR-18: Zero-Leak Cryptographic Invariant Architecture
- **Context:** In loosely coupled distributed systems, weak security boundaries can introduce SSRF attacks, cross-tenant IDOR, token leaks in logs, and TOCTOU race conditions.
- **Decision:** Bind all boundaries with 10 strict cryptographic and mathematical invariants: Fail-closed local token storage (social tokens never touch cloud), monotonic fencing tokens (`fence`), two-phase cryptographic approvals (`artifact_sha256`), strict pre-socket SSRF IP validation (blocking private/link-local ranges), constant-time token comparison (`hmac.compare_digest`), automated PII/token log redaction, isolated subprocess VRAM reclamation, ephemeral 24h preview storage with 15-minute signed URLs, and two-phase atomic `.part` disk commits.

---

## 4. Operating Modes

```mermaid
stateDiagram-v2
    [*] --> Standalone: Default Offline / No Cloud Setup
    Standalone --> Connected: Pair with Cloud Plane
    Connected --> RealtimeActive: WebSocket Connected (<500ms Latency)
    RealtimeActive --> PollingFallback: WebSocket Disconnected (180s Jitter Poll)
    PollingFallback --> RealtimeActive: WebSocket Re-established
    Connected --> Metered: Bandwidth / Battery Throttling
    Metered --> Connected: AC Power / Uncapped Network
    Connected --> Standalone: Cloud Outage / Offline Toggle
```

1. **Standalone Mode (Zero Cloud):**
   - Serves local Next.js Studio on `http://127.0.0.1:8765`.
   - Uses local SQLite `data/jobs.db` and local directories.
   - All transcription, face tracking, rendering, and manual exports run without an internet connection.
   - Social publishing runs directly via local OAuth tokens.
2. **Connected Realtime Mode (Default Hybrid):**
   - Paired with Render API and Supabase Realtime.
   - Mobile and remote browsers receive instant progress updates.
   - Workstation claims new jobs in <500ms via WebSocket push.
3. **Metered / Degraded Mode:**
   - Triggered when host network is metered, battery is low, or monthly free-tier quota approaches 80%.
   - Suspends automatic preview video generation (metadata-only review).
   - Pauses non-essential model downloads and limits video download chunk sizes.
