# 05 — API Specification & Dual-Channel Sync Protocol (V3.1 Hardened)

## 1. REST API Interface Conventions

The Cloud Control Plane exposes versioned, strictly typed REST endpoints over HTTPS:
- **Base URL:** `https://api.yourstudio.com/api/v1`
- **Data Format:** JSON UTF-8
- **Authentication:**
  - **Browser Users:** Short-lived Supabase Access JWT passed via `Authorization: Bearer <jwt>` or HTTP-only session cookie.
  - **Edge Workers:** 256-bit cryptographically random device bearer token passed via `X-Worker-Token` header, validated using constant-time `hmac.compare_digest`.
- **Payload Limits:** Strict 64 KiB request default; 256 KiB sync batch limit; zero multi-part file uploads accepted on the Render API.

---

## 2. Dual-Channel Edge Sync Architecture

Architecture V3.1 introduces a **Dual-Channel Sync Model**:
1. **Fast-Path Channel (Supabase Realtime WebSockets):** Pushes new job notifications to the edge in **<500ms**, eliminating blind polling delays.
2. **Durable-Path Channel (`POST /api/v1/worker/sync`):** Handles lease renewals, outbox acknowledgments, and acts as an automatic fallback when WebSockets disconnect.

```mermaid
sequenceDiagram
    autonumber
    actor Creator as Mobile Studio (Phone)
    participant Cloud as Cloud API / Supabase
    participant RT as Supabase Realtime WSS
    participant Worker as Edge Workstation

    Creator->>Cloud: POST /projects/{id}/jobs (Creates RENDER Job)
    Cloud->>RT: Postgres INSERT event triggers CDC
    RT-->>Worker: WSS Push: { event: "NEW_JOB", job_id: "job_123" }
    Note over Worker: Instant Pickup (<500ms latency)
    
    Worker->>Cloud: POST /worker/sync (Claims job & sets 120s lease)
    Cloud-->>Worker: 200 OK (Job payload & fence=1)
    
    loop Every 30s during Render
        Worker->>Cloud: POST /worker/sync (Heartbeat + 120s Lease Extension)
        Cloud-->>Worker: 200 OK (Lease renewed)
    end
```

---

## 3. Realtime Push Implementation (Python Edge Worker)

The edge worker subscribes to the Supabase Realtime channel at startup:

```python
from supabase import create_client, Client
import logging

logger = logging.getLogger("yt_clipping.realtime")

class RealtimeJobDispatcher:
    def __init__(self, supabase_url: str, supabase_key: str, device_id: str):
        self.supabase: Client = create_client(supabase_url, supabase_key)
        self.device_id = device_id

    def start_listener(self, on_job_callback):
        """Listens for instant Postgres INSERT events on the jobs table."""
        def handle_insert(payload):
            new_record = payload.get("new", {})
            target_device = new_record.get("device_id")
            if target_device in (self.device_id, None) and new_record.get("state") == "QUEUED":
                logger.info(f"[⚡] Instant Realtime Job Push Received: {new_record.get('id')}")
                on_job_callback(new_record.get("id"))

        channel = self.supabase.channel("job-dispatcher")
        channel.on(
            "postgres_changes",
            event="INSERT",
            schema="private",
            table="jobs",
            callback=handle_insert
        )
        channel.subscribe()
        logger.info("[+] Subscribed to Supabase Realtime WSS channel.")
```

---

## 4. Mobile Offline Notification Bridge (Telegram / Discord)

If a user queues a job from mobile while their home workstation is turned off:
1. When a job is enqueued, the Cloud API checks `devices.last_seen`.
2. If `last_seen > 5 minutes ago`, the cloud API dispatches an instant webhook to the user's **Telegram** or **Discord** channel:
   > ⚠️ **Workstation Offline:** Job `job-podcast-highlights` was queued, but your home PC (`DESKTOP-GTX1650`) has been offline for 12 minutes. Power it on to begin rendering.
3. The job remains safely buffered in PostgreSQL until the workstation turns on.

---

## 6. Device Pairing & Zero-State Onboarding Endpoints

### 6.1 Start Pairing Session (`POST /devices/pair/start`)
Invoked by user in the Cloud Web Studio when clicking **"+ Connect New Compute Node"**:
- **Access:** Authenticated Workspace Member
- **Response:**
  ```json
  {
    "pairing_code": "CLIP-8492",
    "expires_at": "2026-11-23T11:05:00Z",
    "bootstrap_url": "https://api.yourstudio.com/join/CLIP-8492",
    "powershell_command": "irm https://api.yourstudio.com/join/CLIP-8492 | iex"
  }
  ```

### 6.2 Complete Pairing Handshake (`POST /worker/pair/finish`)
Invoked by the newly installed laptop's PowerShell script:
- **Access:** Public (gated by single-use `pairing_code`)
- **Request:**
  ```json
  {
    "pairing_code": "CLIP-8492",
    "public_key": "MCowBQYDK2VwAyEA...",
    "hostname": "LAPTOP-NEW-COMPUTE",
    "hardware_profile": {
      "os": "Windows 11",
      "cpu": "Intel Core i5-12500H",
      "ram_gb": 16.0,
      "gpu_name": "NVIDIA GeForce RTX 3050 Ti Laptop GPU",
      "vram_mb": 4096,
      "encoder_supported": "h264_nvenc"
    }
  }
  ```
- **Response:**
  ```json
  {
    "device_id": "dev_98fa-109b-43ac",
    "encrypted_device_token": "a98dfb012c...",
    "assigned_profile": "balanced",
    "sync_endpoint": "https://api.yourstudio.com/api/v1/worker/sync",
    "realtime_endpoint": "wss://yourproject.supabase.co/realtime/v1/websocket"
  }
  ```
The client stores the decrypted device token in Windows Credential Manager and begins its sync loops.


Request payload:
```json
{
  "protocol_version": 1,
  "device_id": "dev_7c9f28a1-3b4e-4e6a-9b12-88f129a034bc",
  "cursor": "cursor_evt_1048",
  "capacity": {
    "heavy_slots_free": 1,
    "battery_state": "AC_POWER",
    "network_mode": "unmetered",
    "free_disk_gb": 48.5
  },
  "heartbeat": {
    "worker_version": "3.1.0",
    "uptime_seconds": 18420,
    "active_job_id": "job_98fa7c12"
  },
  "leases": [
    {
      "job_id": "job_98fa7c12",
      "fence": 14
    }
  ],
  "events": [
    {
      "event_id": "evt_01HXYZ9827",
      "job_id": "job_98fa7c12",
      "fence": 14,
      "seq": 22,
      "type": "STAGE_PROGRESS",
      "stage": "TRANSCRIBING",
      "progress_percent": 65,
      "message": "Whisper transcription 65% complete (chunk 13/20)"
    }
  ]
}
```

Response payload:
```json
{
  "server_time": "2026-11-20T08:00:00Z",
  "cursor": "cursor_evt_1049",
  "acked_event_ids": [
    "evt_01HXYZ9827"
  ],
  "rejected_event_ids": [],
  "leases": [
    {
      "job_id": "job_98fa7c12",
      "fence": 14,
      "expires_at": "2026-11-20T08:02:00Z"
    }
  ],
  "commands": [],
  "next_sync_seconds": 30,
  "policy_version": 4
}
```
