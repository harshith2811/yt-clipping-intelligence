# Local-First Hybrid Architecture V3.1 (Hardened) — Complete Specification & System Notes

This directory contains the modularized, battle-hardened architectural specifications, operational blueprints, and codebase bridge plans for **YouTube Clipping Intelligence** (`yt-clipping-intelligence`).

These files are the **design specification**. Some parts are not built yet: [PROGRESS.md](PROGRESS.md) is the source of truth for what exists and what has been verified, and [DECISIONS_LOG.md](DECISIONS_LOG.md) records decisions made while building.

The job lifecycle from submission to publish is drawn in [job-lifecycle-sequence.svg](job-lifecycle-sequence.svg).

---

## What Makes V3.1 "Rock Solid"?

Architecture V3.1 takes the baseline hybrid architecture and engineers away the real-world operational bottlenecks:

1. **Instant Pickup Latency (<500ms):** Replaced blind 180s polling with an outbound **Supabase Realtime WebSocket** subscription. Jobs queued on mobile start processing on your PC in under half a second.
2. **2.5x Pipeline Throughput:** Implemented **Decoupled 3-Domain Hardware Pipelining** (Network $\leftrightarrow$ Compute/ASR $\leftrightarrow$ NVENC ASIC) to overlap download and encode stages without exceeding 4 GB VRAM.
3. **Zero Sleep Stalls:** Integrated native Windows Kernel execution state locking (`SetThreadExecutionState`) to prevent laptops and desktops from sleeping during renders while allowing the monitor to sleep.
4. **Self-Healing Windows Crashes & Reboots:** Configured Windows Task Scheduler auto-start and an exponential backoff file-lock retry decorator to survive Windows Updates and antivirus file inspections.
5. **Crisp 720p 1.5MB Micro-Proxies:** Upgraded blurry 360p previews to pin-sharp 720×1280 24fps CRF 25 video (<1.5 MB) with automated 24-hour storage pruning and zero-bandwidth transcript fallback.
6. **Zero Supabase Inactivity Pausing:** An automated 4-day micro-heartbeat cron (`SELECT 1 FROM workspaces LIMIT 1;`) permanently shields Supabase free projects from pausing after 7 days.
7. **Disaster-Proof Social Token Vault:** Local OAuth refresh tokens are encrypted into an **AES-256-GCM portable backup blob** (`social_tokens.vault`) that can be safely synced to Google Drive or OneDrive.

---

## Modular Documentation Sitemap

| Module | File | Core Topics Covered |
|---|---|---|
| **00** | [00_EXECUTIVE_SUMMARY_AND_DECISIONS.md](00_EXECUTIVE_SUMMARY_AND_DECISIONS.md) | V1 vs V2 vs V3 vs V3.1 evolution, ADR-01 through ADR-16, operating modes (Standalone, Connected Realtime, Metered), ₹0 cost mandate. |
| **01** | [01_TOPOLOGY_AND_TRUST_BOUNDARIES.md](01_TOPOLOGY_AND_TRUST_BOUNDARIES.md) | System topology diagram (Mermaid), Realtime WSS, Telegram/Discord offline alerts, component ownership matrix, free-tier envelopes. |
| **02** | [02_EDGE_DATA_PLANE_AND_GPU_PIPELINE.md](02_EDGE_DATA_PLANE_AND_GPU_PIPELINE.md) | 11-stage pipeline, Decoupled 3-Domain Pipelining (2.5x speedup), CTranslate2 vs PyTorch 4GB VRAM puzzle, isolated subprocesses, 720p micro-proxies. |
| **03** | [03_NATIVE_VS_DOCKER_DEPLOYMENT.md](03_NATIVE_VS_DOCKER_DEPLOYMENT.md) | Windows `SetThreadExecutionState` power lock, Task Scheduler self-healing, Antivirus file-lock retry decorator, optional Docker specs, 15-point parity gate. |
| **04** | [04_PERSISTENCE_STATE_AND_LEASES.md](04_PERSISTENCE_STATE_AND_LEASES.md) | Dual-persistence (Cloud Postgres vs Edge SQLite WAL), `local_outbox` zero-loss telemetry, monotonic fencing tokens, crash & reboot resumption. |
| **05** | [05_API_SPEC_AND_SYNC_PROTOCOL.md](05_API_SPEC_AND_SYNC_PROTOCOL.md) | Fast-path Supabase Realtime WSS (<500ms pickup), durable `POST /worker/sync` fallback, Telegram/Discord offline device bridge, schema specs. |
| **06** | [06_BANDWIDTH_AND_PREVIEW_POLICY.md](06_BANDWIDTH_AND_PREVIEW_POLICY.md) | Crisp 720p 1.5MB micro-proxies, interactive vector transcript scrubber, automated 24h cloud storage pruning, worked 100-video monthly budget. |
| **07** | [07_SOCIAL_PUBLISHING_ADAPTERS.md](07_SOCIAL_PUBLISHING_ADAPTERS.md) | Residential IP advantage, AES-256-GCM portable token vault backup, YouTube/IG/FB/Threads adapters, two-stage approval gate, `RECONCILE_REQUIRED` guard. |
| **08** | [08_SECURITY_QUOTAS_AND_CIRCUIT_BREAKERS.md](08_SECURITY_QUOTAS_AND_CIRCUIT_BREAKERS.md) | Layered request admission, SQLite YouTube quota point tracker (80% auto-pause), circuit breakers, threat model & SSRF mitigations. |
| **09** | [09_IMPROVISATIONS_AND_REPO_BRIDGE_PLAN.md](09_IMPROVISATIONS_AND_REPO_BRIDGE_PLAN.md) | 8 hardened architectural improvisations, concrete mapping to existing codebase modules, 5-phase execution roadmap. |
| **10** | [10_ZERO_STATE_ONBOARDING_AND_PAIRING.md](10_ZERO_STATE_ONBOARDING_AND_PAIRING.md) | Zero-state laptop setup, 1-line PowerShell web bootstrapper (`install.ps1`), automated GPU/VRAM doctor, model provisioning, and cryptographic pairing. |
| **11** | [11_COMPREHENSIVE_EDGE_CASE_MATRIX.md](11_COMPREHENSIVE_EDGE_CASE_MATRIX.md) | 38 mission-critical edge cases across 8 operational domains (live streams, TDR driver crash, CDN token expiration, duplicate posts, disk full, etc.). |
| **12** | [12_ZERO_LEAK_SECURITY_AND_TIGHT_CONTRACT_INVARIANTS.md](12_ZERO_LEAK_SECURITY_AND_TIGHT_CONTRACT_INVARIANTS.md) | **10 Non-Negotiable Contract Invariants**, strict SSRF kernel firewall, constant-time checks, automated log redaction, and database RLS. |
| **13** | [13_OPEN_SOURCE_ECOSYSTEM_AND_REUSABLE_ASSETS.md](13_OPEN_SOURCE_ECOSYSTEM_AND_REUSABLE_ASSETS.md) | **Hybrid Architecture Open-Source Ecosystem**: Analysis of Prefect (hybrid data boundary), Tdarr (distributed GPU/FFmpeg nodes), GitHub Actions Runner (outbound long-poll pairing), ComfyDeploy (mobile-to-GPU dispatch), Livepeer (consumer GPU transcoding), and SupoClip (AGPL-3.0, studied only). |

---

## Core System Principles at a Glance

1. **₹0 Infrastructure Cost:** Operates 100% within free tiers (Render Free Web Service + Static Site, Supabase Free PostgreSQL/Auth/Storage). No credit card required.
2. **Instant Pickup & Sub-Second Latency:** Outbound WebSocket connection to Supabase Realtime triggers job execution in **<500ms**.
3. **Decoupled 3-Domain Hardware Pipelining:** Network I/O, ASR compute, and dedicated NVENC silicon ASICs overlap safely, boosting throughput by **2.5x** without exceeding 4 GB VRAM.
4. **Audio-First Acquisition:** Ingests only ~30–45 MB mono audio for transcription and scoring. Downloads only the selected 45-second video spans, slashing bandwidth by 95%+.
5. **Self-Healing Windows Daemon:** Native Windows `SetThreadExecutionState` prevents sleep during renders. Task Scheduler restarts the daemon on unexpected reboots, and resilient retry loops bypass antivirus file locks.
6. **Residential IP Social Publishing:** Dispatches approved Shorts to YouTube, Instagram, and Facebook directly from the user's home IP, bypassing cloud datacenter bot detection, protected by a fail-closed human approval release gate.
7. **Zero-Touch Laptop Onboarding:** A fresh laptop with zero dependencies pastes a single command (`irm ... | iex`) to auto-provision Python, static FFmpeg, verified AI models, and pair in under 2 minutes.
8. **Zero-Leakage Cryptographic Contract:** 10 strict invariants eliminate every known loophole: fail-closed token isolation, monotonic fencing, pre-socket SSRF firewalls, and database Row-Level Security.
