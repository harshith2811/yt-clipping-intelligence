# 07 — Social Publishing Adapters & Residential Dispatch Engine (V3.1 Hardened)

## 1. The Residential IP Publishing Advantage

Cloud datacenter IPs (AWS, Render, GCP, DigitalOcean) are widely flagged by social media platforms (Meta, Google, TikTok) as automated scraping or spam vectors, often causing instant account suspensions or CAPTCHA challenges.

By executing social uploads **directly from the user's home workstation**:
- Media bytes originate from a legitimate, residential ISP IP address.
- Traffic behaves identically to a creator manually uploading via desktop browser or phone.
- **Fail-Closed Credential Security:** Long-lived publishing refresh tokens remain stored exclusively on the user's local machine inside the OS Credential Vault. They are **never** transmitted to or stored on cloud servers.

---

## 2. Hardened Encrypted Token Vault (`social_tokens.vault`)

### 2.1 The Hard Drive Failure Dilemma
In Architecture V3, social tokens were stored solely in the Windows Credential Manager. If the workstation's SSD crashed or Windows was reinstalled, all social account OAuth connections were lost, forcing manual re-authorization.

### 2.2 The AES-256-GCM Solution (ADR-16)
Architecture V3.1 introduces a portable, encrypted token vault:
1. When an account is connected, the token payload is encrypted using **AES-256-GCM** derived from a user master passphrase via PBKDF2 (100,000 iterations).
2. The encrypted blob is exported to `data/vaults/social_tokens.vault`:
   ```json
   {
     "vault_version": 1,
     "kdf": "PBKDF2-HMAC-SHA256",
     "salt": "d98fa109...",
     "nonce": "71b0c9...",
     "ciphertext": "a98df0b2...",
     "tag": "e18f20..."
   }
   ```
3. This single file can be safely synchronized to the user's **Google Drive, OneDrive, or Dropbox**.
4. **Instant Disaster Recovery:** On a newly formatted PC, entering the passphrase restores all YouTube, Instagram, and Facebook publishing tokens in 5 seconds without touching any cloud database.

---

## 3. Platform Adapter Specifications

```mermaid
flowchart TD
    App[Approved Artifact + Immutable Manifest] --> Gate{Human Approval Verified?}
    Gate -- No --> Block[Blocked: Review Required]
    Gate -- Yes --> Dispatcher[Local Publishing Dispatcher]

    Dispatcher --> YT[YouTube Adapter: Resumable Upload Chunks]
    Dispatcher --> IG[Instagram Reels Adapter: Graph API rupload]
    Dispatcher --> FB[Facebook Pages Adapter: video_reels 3-Phase]
    Dispatcher -.-> TH[Threads Adapter: Optional Staging Fetch]

    YT --> Rec[Publishing Receipts Ledger & Deduplication]
    IG --> Rec
    FB --> Rec
    TH --> Rec
```

### 3.1 YouTube Data API v3 Adapter
- **Endpoint:** `POST https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`
- **Protocol:** Google Resumable Upload protocol.
- **Chunk Size:** 1 MiB aligned byte chunks (must be multiples of 256 KiB).
- **Shorts Auto-Detection:** Vertical 9:16 aspect ratio + duration $\le 60$ seconds is automatically categorized as a Short by YouTube.
- **Default Privacy:** Posts default to `private` or `unlisted` for operator safety until explicitly approved for public launch.
- **Local Quota Accounting:** Edge SQLite logs daily quota points (1,600 units per upload). Alerts user when approaching 80% of Google's 10,000 daily limit.

### 3.2 Instagram Reels Adapter (Professional Accounts)
- **Eligibility:** Business or Creator accounts connected to a Facebook Page.
- **Flow:**
  1. `POST /{ig-user-id}/media` with `media_type=REELS` and `upload_type=resumable`. Returns an upload session URI.
  2. Stream video bytes via `POST` to `rupload.facebook.com` with `offset` and `file_size` headers.
  3. Poll `GET /{container-id}?fields=status_code` until status reaches `FINISHED`.
  4. `POST /{ig-user-id}/media_publish` with `creation_id` to release the Reel publicly.

### 3.3 Facebook Pages Adapter (Page Video Reels)
- **Target:** Authorized Facebook Page (not personal timelines).
- **3-Phase Flow:**
  1. **Phase 1 (Start):** `POST /{page-id}/video_reels` with `upload_phase=start`. Returns `video_id` and upload URL.
  2. **Phase 2 (Transfer):** Stream binary bytes to `rupload.facebook.com/video-upload/...`.
  3. **Phase 3 (Finish):** `POST /{page-id}/video_reels` with `upload_phase=finish`, setting title, description, and `video_state=PUBLISHED`.

---

## 4. The Human Release Gate & Zero Blind Retries

### 4.1 Strict Two-Stage Lifecycle
```
[Stage A: Render & QA] 
       │
       ▼
[Status: REVIEW_REQUIRED] ◄── Operator reviews in Cloud Studio
       │
       ├─ Operator Clicks "Approve & Publish"
       ▼
[Stage B: Publish Intent]
       │
       ▼
[Edge Worker Claims Publish Task & Dispatches via Residential IP]
```

### 4.2 The `RECONCILE_REQUIRED` Guardrail (Zero Blind Retries)
The most dangerous failure mode in automated social publishers is a **network timeout during the final publish request**:
- The platform may have successfully published the video, but the response packet was lost.
- If the worker blindly retries, it posts an accidental **duplicate video**, annoying viewers and harming channel analytics.

**The Architecture V3.1 Rule:**
1. If an upload or publish request times out or disconnects after bytes were transferred, the job state enters `RECONCILE_REQUIRED`.
2. The worker is **strictly forbidden** from re-uploading bytes.
3. The worker must query the platform's status endpoint (e.g. `GET /{container-id}` or `videos.list(id)`) to check if the asset was processed.
4. Only if the platform confirms the session was completely lost and no post exists can the user authorize a fresh retry.

---

## 5. Repository Quirk 3 Resolution: Standardizing OmniPost on Port 3300

All configurations, Next.js rewrites, and environment templates are standardized to **Port 3300**:
```javascript
// frontend/next.config.mjs
const OMNIPOST_URL = process.env.OMNIPOST_BACKEND_URL || 'http://127.0.0.1:3300';
```
This ensures social publishing requests proxy seamlessly from the Next.js Studio to the OmniPost publishing daemon.
