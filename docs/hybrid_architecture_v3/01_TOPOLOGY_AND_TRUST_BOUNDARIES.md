# 01 — System Topology & Trust Boundaries (V3.1 Hardened)

## 1. Physical & Network Topology

The architecture divides the system into three distinct security and runtime zones:
1. **The Remote Client Zone:** Desktop and mobile browsers accessing the studio over public HTTPS.
2. **The Cloud Control Plane:** Hosted on Render.com with Supabase managed services. Operates strictly as a metadata coordinator.
3. **The Local Edge Compute Zone:** The user's workstation running a native supervisor behind home NAT/firewall.

```mermaid
flowchart TB
  subgraph Public Internet
    U[Remote Browser / Mobile Safari]
    SRC[Authorized Video / Audio Source]
    SOC[YouTube / Instagram / Facebook / Threads]
    AI[Optional Gemini Flash API]
    NOTIF[Telegram / Discord Webhook Alert]
  end

  subgraph Cloud Control Plane [Render.com + Supabase Free]
    UI[Render Static Site: Next.js Export]
    API[Render Web API: FastAPI Coordinator]
    PG[(Supabase PostgreSQL: Metadata & Leases)]
    AU[Supabase Auth: User Session JWTs]
    ST[(Supabase Storage: Opt-in 720p Proxies)]
    RT[Supabase Realtime: WebSocket Engine]
    CRON[Micro-Heartbeat 4-Day Keepalive]
  end

  subgraph Edge Compute Zone [User Workstation: i5-10300H + GTX 1650]
    direction TB
    LUI[Local Studio Browser on 127.0.0.1:8765]
    EW[Native Worker Supervisor: yt_clipping.worker]
    PWR[Windows Power Lock: SetThreadExecutionState]
    SCHED[Windows Task Scheduler: Self-Healing Boot]
    SQ[(Local SQLite WAL: Canonical State & Outbox)]
    FS[(Local NVMe SSD: Media Cache & Exports)]
    ML[ASR Subprocess: Faster-Whisper + Silero VAD]
    FF[Render Subprocess: FFmpeg NVENC + YuNet ONNX]
    PUB[Publishing Engine & Encrypted Token Vault]
  end

  %% Client interactions
  U -->|HTTPS Static HTML/JS| UI
  U <-->|HTTPS JSON + JWT| API
  U <-->|Auth Sign-in / MFA| AU
  U -->|Signed URL Read: 720p 1.5MB Proxy| ST

  %% Cloud internal links
  API <-->|TLS Pooled Conn (PgBouncer)| PG
  API -->|Generate Scoped Signed Upload URL| ST
  PG -->|CDC Table Triggers| RT
  CRON -->|Ping SELECT 1 every 4d| PG
  API -.->|Device Offline >5m| NOTIF

  %% Edge pull interactions (Outbound ONLY)
  EW <-->|WSS Outbound Realtime Subscription (<500ms)| RT
  EW <-->|HTTPS POST /worker/sync (Fallback & Leases)| API
  EW -->|Direct Upload: 720p Proxy (<1.5 MB)| ST
  SRC -->|Audio/Video Stream (Range chunks)| EW
  EW <-->|Text Prompts Only (Opt-in)| AI
  PUB -->|Direct Resumable Upload (Residential IP)| SOC

  %% Edge internal links
  LUI -->|Loopback HTTP + Ephemeral Token| EW
  SCHED -->|Auto-Starts on Boot| EW
  EW -->|Prevents Sleep while Jobs Active| PWR
  EW <--> SQ
  EW <--> FS
  EW -->|Spawns with isolated VRAM| ML
  EW -->|Spawns with hardware encoder| FF
  EW -->|Invokes with local OAuth secrets| PUB

  %% Class styling
  classDef cloud fill:#0f172a,stroke:#38bdf8,stroke-width:2px,color:#f8fafc;
  classDef edge fill:#022c22,stroke:#34d399,stroke-width:2px,color:#f8fafc;
  classDef external fill:#1e1b4b,stroke:#a78bfa,stroke-width:2px,color:#f8fafc;

  class UI,API,PG,AU,ST,RT,CRON cloud;
  class LUI,EW,PWR,SCHED,SQ,FS,ML,FF,PUB edge;
  class U,SRC,SOC,AI,NOTIF external;
```

---

## 2. Inbound vs Outbound Data Flow Rules

> [!IMPORTANT]
> **Zero Inbound Ports on the Workstation:** The edge device never opens a public port, never runs an ngrok/Cloudflare tunnel, and never accepts inbound connections from Render or the internet. All communication is **outbound-initiated HTTPS and persistent outbound WebSockets** by the edge worker.

| Route | Initiator | Protocol | Payload Type | Latency & SLA |
|---|---|---|---|:---:|
| Remote Browser -> Render Static | Browser | HTTPS GET | Compressed JS/CSS/HTML | <100ms (Edge CDN) |
| Remote Browser <-> Render API | Browser | HTTPS JSON | REST metadata, commands, approvals | 100–300ms |
| Render API <-> Supabase Postgres | Render API | TLS TCP | SQL statements, leases, state | <10ms |
| **Edge Worker <-> Supabase Realtime** | **Edge Worker** | **WSS (Outbound)** | **Instant Job Push Notifications** | **<500ms** |
| **Edge Worker <-> Render API** | **Edge Worker** | **HTTPS POST** | **Sync JSON (heartbeat, outbox, leases)** | **30s–180s** |
| Edge Worker -> Media Source | Edge Worker | HTTPS GET | Raw audio streams, video byte ranges | Direct ISP |
| Edge Worker -> Supabase Storage | Edge Worker | HTTPS PUT | Compressed 720p preview video (<1.5 MB) | Fast stream |
| Edge Worker -> Social Providers | Edge Worker | HTTPS POST/PUT | Resumable video upload (final 9:16 Short) | Direct ISP |
| Local Browser -> Local Worker | Local User | HTTP Loopback | Studio UI & video streaming (`127.0.0.1:8765`) | <5ms |

---

## 3. Component Ownership Matrix

| Component | Owns & Manages | Must NEVER Do |
|---|---|---|
| **Render Static Frontend** | - Fast, cached studio UI delivery<br>- Client-side Zustand stores<br>- Word-level subtitle preview scrubbing | - Store platform API keys or OAuth secrets<br>- Execute ML models or video rendering<br>- Assume edge workstation is online |
| **Render Web API Facade** | - User authentication & workspace authorization<br>- Atomic job leasing & monotonic fencing<br>- Quota counters & rate-limiting<br>- Telegram/Discord offline alerts | - Download source video or audio bytes<br>- Start FFmpeg or run ML inference<br>- Proxy heavy media bytes to users<br>- Store state on ephemeral local disk |
| **Supabase Cloud** | - PostgreSQL relational metadata<br>- Realtime Change-Data-Capture (CDC) push<br>- User authentication (JWT issuance)<br>- Private storage for 720p review proxies | - Store raw/final source videos by default<br>- Expose admin service-role keys to clients<br>- Act as a general-purpose file CDN |
| **Edge Worker Supervisor** | - Local SQLite state & outbox<br>- Staggered 3-domain hardware pipelining<br>- Windows OS Execution State sleep lock<br>- Hardware FFmpeg rendering & QA<br>- Direct social media uploading | - Accept arbitrary bash or shell commands<br>- Expose public HTTP listeners<br>- Bypass human approval gates<br>- Allow concurrent GPU tensor execution |
| **Publishing Adapters** | - Local OAuth token refresh & vault storage<br>- AES-256-GCM portable token backups<br>- Provider-specific resumable chunking<br>- Reconciliation of interrupted posts | - Automatically retry ambiguous uploads<br>- Blindly repost on network timeout<br>- Transmit user social tokens to the cloud |
| **Compute Onboarding Engine** | - Ephemeral pairing challenge issuance<br>- 1-line PowerShell installer generation<br>- Automated hardware capability tagging<br>- Single-use token key exchange | - Grant permanent access without pairing code<br>- Transmit pre-baked secrets in bootstrapper<br>- Require manual system PATH configuration |

---

## 4. Zero-State Compute Onboarding Boundary

When a new laptop or workstation joins the platform:
1. **Zero Pre-Installed Tools Required:** The machine does not require pre-installed Python, FFmpeg, or model weights.
2. **Ephemeral Scoped Pairing Token:** The cloud generates a single-use, 10-minute code (e.g. `CLIP-8492`).
3. **One-Line Web Bootstrapper:** The user executes `irm https://api.yourstudio.com/join/CLIP-8492 | iex`.
4. **Hardware-Inferred Capability Registration:** The bootstrapper probes local GPU, VRAM, and encoders, auto-downloads verified models, and registers the node in Supabase with its true hardware profile (`balanced`, `hybrid_low_vram`, or `eco_cpu`).
5. **Vault Handshake:** A 256-bit device token is delivered via public-key encryption and placed directly into Windows Credential Manager.

---

## 5. Free-Tier Envelope & Inactivity Protections

### 4.1 Render.com Free Tier Protection
- **Static Site:** Free hosting, global CDN, zero cold start.
- **Web Service:** Free instance with **512 MB RAM** and **0.5 vCPU**.
- **Sleep Policy:** Free web services sleep after ~15 minutes of inactivity. When asleep, incoming requests take 30–50 seconds to wake up (cold start).
- **Hardened Mitigation:** 
  1. The Static Next.js frontend boots instantly.
  2. The Edge Worker uses persistent WebSockets with Supabase Realtime, so Render's sleep state **never delays edge processing**.

### 4.2 Supabase Free Tier Protection
- **Database:** 500 MB storage capacity.
- **File Storage:** 1 GB storage limit, 50 MB per-file upload cap.
- **Egress:** 5 GB/month uncached egress.
- **7-Day Auto-Pause Prevention (Hardened ADR-15):** A zero-cost GitHub Action or edge worker cron executes a single lightweight ping (`SELECT 1 FROM workspaces LIMIT 1;`) every **4 days**, ensuring Supabase projects stay 100% active indefinitely.
- **Automated 24h Storage Pruning:** Previews older than 24 hours are automatically removed, keeping storage footprint under 50 MB.

### 4.3 Google & Meta Developer Quotas
- **YouTube Data API v3:** 10,000 daily quota units baseline.
- **Meta Graph API:** 200 calls/hour per app user.
- **Hardened Safeguard:** Local SQLite tracks daily quota points, warning the user at 80% capacity to prevent unexpected API lockout.
