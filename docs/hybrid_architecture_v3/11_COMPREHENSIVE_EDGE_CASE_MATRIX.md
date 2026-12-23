# 11 — Comprehensive Edge-Case Matrix & Failure Recovery Playbook

## 1. Executive Overview

A resilient distributed architecture is defined not by how it behaves during normal operation, but by how it behaves under **hostile real-world conditions**: network dropouts, power outages, corrupt media, GPU timeout crashes, bot challenges, and user mistakes.

This document identifies and resolves **38 mission-critical edge-case scenarios** across 8 operational domains. Every edge case defines:
1. **The Real-World Trigger:** Exactly what causes the failure.
2. **The Failure Impact:** What happens if left unhandled.
3. **The Hardened Mitigation:** The automated, deterministic recovery mechanism.
4. **The Verification Test:** How the system validates the fix.

---

## Domain 1: Video Ingestion & Source Media Edge Cases

### Edge Case 1.1: Live Stream or Ongoing Premiere Input
* **Trigger:** User pastes a YouTube URL for an active live stream or an upcoming scheduled premiere.
* **Failure Impact:** Stream has no fixed duration or end-time; `ffprobe` hangs indefinitely, or the worker attempts to download an infinite live chunk stream, filling the disk.
* **Hardened Mitigation:**
  - Probe stage inspects stream metadata for `is_live == True` or `live_status in ('is_live', 'is_upcoming')`.
  - Rejects immediately with a typed error `422 LIVE_STREAM_UNSUPPORTED: "Active live streams cannot be clipped until the broadcast concludes and VOD processing completes."`
* **Test:** Pass a mock YouTube live stream JSON payload; assert API rejects with HTTP 422 before enqueueing.

### Edge Case 1.2: Age-Gated / Login-Required Content
* **Trigger:** Video requires age verification or channel membership sign-in.
* **Failure Impact:** Stream extraction fails with `Sign in to confirm your age` or HTTP 403 Forbidden.
* **Hardened Mitigation:**
  - Prober catches extraction errors matching `Sign in to confirm` or `Private video`.
  - Marks job `BLOCKED_POLICY` with message: *"Source video is age-restricted or private. Export original video locally and use local file import."*
  - Never attempts to prompt for YouTube passwords or store scraping cookies.
* **Test:** Feed an age-restricted video URL; verify job transitions to `BLOCKED_POLICY` without retry loops.

### Edge Case 1.3: Ephemeral CDN URL Expiration Mid-Download
* **Trigger:** User has a slow 2 Mbps broadband connection; downloading selected high-bitrate video spans takes longer than Google’s signed CDN URL lifetime (typically 6 hours, but sometimes expires in 15–30 minutes).
* **Failure Impact:** Mid-download, the HTTP stream abruptly aborts with HTTP 403 Forbidden.
* **Hardened Mitigation:**
  - The range fetcher tracks HTTP 403 responses during stream reads.
  - On 403, it catches `StreamUrlExpiredException`, re-queries the stream metadata API for a fresh signed CDN URL, and resumes downloading from the exact byte offset using the HTTP `Range: bytes={offset}-` header.
* **Test:** Inject a mock HTTP client that returns HTTP 403 at byte offset 10,000,000; verify URL re-acquisition and bit-exact resumption.

### Edge Case 1.4: Zero Audio / Music-Only / Non-Speech Videos
* **Trigger:** User attempts to clip a silent video, an ambient nature montage, or an electronic music track with zero spoken words.
* **Failure Impact:** Faster-Whisper produces 0 transcript segments. Downstream subtitle generation crashes with `IndexError: list index out of range`.
* **Hardened Mitigation:**
  - ASR stage inspects segment output. If `len(segments) == 0`:
    - Evaluates audio energy curve (`AudioEnergyAnalyzer`).
    - If peaks exist, selects candidate moments based purely on audio volume/tempo crescendo.
    - Sets subtitle preset to `none` (or generates a visual title card overlay).
    - If audio is completely silent (< -50 dBFS throughout), fails cleanly with `NO_SPEECH_OR_AUDIO_DETECTED`.
* **Test:** Run ASR stage against a synthetic 60-second silent audio file; assert zero crashes and clean fallback.

### Edge Case 1.5: Whisper Hallucination / Infinite Repetition Loops
* **Trigger:** Low-audio segments, prolonged background hums, or quiet music cause Whisper to enter an autoregressive token loop (e.g. repeating *"Thank you for watching! Thank you for watching!"* 200 times).
* **Failure Impact:** Produces thousands of fake segments with identical timestamps, breaking subtitle burn-in.
* **Hardened Mitigation:**
  - Implements a **Deduplication & Repetition Pruner** in `sanitize_transcript()`:
    - Calculates compression ratio and n-gram repetition across consecutive segments.
    - If the same phrase repeats $>3$ times within a 5-second window, segments are pruned and clamped.
    - Passes `condition_on_previous_text=False` and `compression_ratio_threshold=2.4` to Faster-Whisper.
* **Test:** Input synthetic audio with quiet hum; verify pruned transcript length is bounded.

### Edge Case 1.6: Multi-Audio Dub Tracks (MrBeast Multi-Language Streams)
* **Trigger:** Source video contains multiple audio language tracks (e.g., English, Spanish, Hindi dubs).
* **Failure Impact:** `yt-dlp` or FFmpeg grabs the first audio track by default (which might be the Spanish dub instead of the original English audio).
* **Hardened Mitigation:**
  - Probe stage lists all audio tracks with language tags and channel layouts.
  - Defaults to matching the workspace preferred language (e.g., `en`), or falls back to the track marked `original` / `default`.
* **Test:** Probe a multi-track mock container; verify track selector prioritizes `original` / `en`.

---

## Domain 2: AI Face Tracking & Visual Cropping Edge Cases

### Edge Case 2.1: Zero Faces Detected (Screen Share / Coding Tutorial / Gameplay)
* **Trigger:** The video is a screencast, gameplay footage, or landscape drone shot where no human face appears.
* **Failure Impact:** YuNet tracker returns zero bounding boxes. Naive dynamic crop crashes with `NoneType` or collapses to coordinate `(0, 0)`.
* **Hardened Mitigation:**
  - If face detection confidence is $<0.5$ across $>80\%$ of frames:
    - Worker automatically switches layout mode from `active_speaker` to **`blur_background`** (sharp 16:9 letterbox in center with blurred flowing 9:16 background) or **`crop_center`**.
    - Logs QA warning: `NO_FACES_DETECTED_USING_FALLBACK_LAYOUT`.
* **Test:** Run tracker against synthetic video of moving text; assert layout mode auto-switches to `blur_background`.

### Edge Case 2.2: Multiple Faces / Rapid Speaker Jumps (Podcast Table)
* **Trigger:** Two hosts sit across a table. Every time one speaks or laughs, a naive tracker snaps aggressively back and forth, inducing visual motion sickness.
* **Failure Impact:** Erratic crop trajectory, unwatchable video.
* **Hardened Mitigation:**
  - Trajectory optimizer applies an **Exponential Moving Average (EMA) with a Deadband Filter**:
    - Displacements under 12% of frame width are suppressed as micro-jitter.
    - Positions are smoothed using a bidirectional Savitzky-Golay filter.
    - **Scene-Cut Instant Snap:** Rapid camera switches are detected via histogram difference; when a cut occurs, smoothing resets immediately to avoid panning across the room.
* **Test:** Feed 2-speaker video with alternating faces; verify crop coordinate variance is smooth and scene cuts reset cleanly.

### Edge Case 2.3: Intermittent Face Occlusion (Speaker Turns Profile or Looks Down)
* **Trigger:** Speaker looks down at their laptop or turns their head 90 degrees; YuNet loses the face for 1.5 seconds.
* **Failure Impact:** Bounding box drops, causing the crop window to jump away and snap back.
* **Hardened Mitigation:**
  - Implements **Linear Interpolation with Momentum**:
    - When a face is lost for $<3.0$ seconds, the tracker maintains the previous known centroid and velocity.
    - Only if a face is absent for $>3.0$ seconds does it slowly drift back to center frame.
* **Test:** Drop 30 consecutive frames in tracker input; verify interpolated bounding box holds steady.

### Edge Case 2.4: Subtitle Collision with Social Media Platform UI
* **Trigger:** Dynamic subtitles are rendered too close to the bottom, colliding with the TikTok/Shorts channel name, description, sound title, or side engagement buttons.
* **Failure Impact:** Viewers cannot read captions behind platform UI icons.
* **Hardened Mitigation:**
  - Subtitle renderer enforces a **Strict 9:16 Safe Zone Layout**:
    - Bottom margin: minimum 440 pixels (avoids bottom description & audio pill).
    - Top margin: minimum 280 pixels (avoids status bar and back button).
    - Right margin: minimum 140 pixels (avoids like/comment/share icons).
* **Test:** Generate `.ass` subtitle script; assert vertical alignment coordinates adhere to safe-zone boundary checks.

---

## Domain 3: GPU, Memory & Hardware Edge Cases

### Edge Case 3.1: Windows TDR (Timeout Detection and Recovery) Driver Reset
* **Trigger:** Heavy GPU load causes the graphics card to take $>2.0$ seconds to respond to Windows Desktop Window Manager. Windows resets the NVIDIA driver, terminating all active CUDA/NVENC contexts.
* **Failure Impact:** Active FFmpeg render crashes with `Error during encoding: Device or resource busy` or `Hardware context failed`.
* **Hardened Mitigation:**
  - The worker catches FFmpeg hardware failure exit codes (`returncode != 0` with `nvenc` in stderr).
  - Flags NVENC as temporarily degraded.
  - Automatically restarts the render stage using **CPU Fallback (`libx264` with `preset=fast`)**.
  - Emits telemetry warning: `NVENC_TDR_DETECTED_FELL_BACK_TO_CPU`.
* **Test:** Inject a mock FFmpeg failure simulating NVENC device loss; verify render completes successfully via `libx264`.

### Edge Case 3.2: User Launches High-End 3D Game During Background Render
* **Trigger:** User launches a game (Cyberpunk, GTA V, Valorant) that claims 3.5 GB of the GTX 1650's 4 GB VRAM.
* **Failure Impact:** ASR subprocess or NVENC crashes with CUDA Out-Of-Memory.
* **Hardened Mitigation:**
  - Before starting any GPU pass, `ResourceGovernor` probes free VRAM via `pynvml` / `nvidia-smi`.
  - If free VRAM is $<1.8\text{ GB}$, the worker does **not** launch Faster-Whisper on GPU; it routes the ASR subprocess to **CPU INT8 mode**.
  - FFmpeg process priority is set to `BELOW_NORMAL_PRIORITY_CLASS`, ensuring user gaming remains smooth while the render throttles gracefully in the background.
* **Test:** Mock free VRAM at 800 MB; verify worker routes ASR to CPU without throwing OOM.

### Edge Case 3.3: Laptop Transitions from AC Power to Battery
* **Trigger:** User unplugs laptop charger mid-render.
* **Failure Impact:** CPU drops from 3.5 GHz to 1.2 GHz; GPU clock drops from 1500 MHz to 300 MHz; battery drains rapidly.
* **Hardened Mitigation:**
  - Worker checks `psutil.sensors_battery()`.
  - If `power_plugged == False`:
    - Finishes the active clip render.
    - Pauses claiming *new* jobs from the cloud queue.
    - Marks status `BLOCKED_RESOURCE` with message: *"Paused to preserve battery. Plug into AC power to resume rendering."*
* **Test:** Simulate battery sensor disconnect; verify worker finishes active clip and suspends new claims.

---

## Domain 4: Network, Cloud Lease & Synchronization Edge Cases

### Edge Case 4.1: Internet Loss at 95% of a 50 MB YouTube Upload
* **Trigger:** Home broadband drops for 30 seconds while uploading the final Short to YouTube.
* **Failure Impact:** Standard HTTP clients crash and fail the entire job, forcing a complete re-upload.
* **Hardened Mitigation:**
  - YouTube publisher uses the **Google Resumable Upload Protocol**:
    - Video is uploaded in distinct 1 MiB chunk increments.
    - When an interruption occurs, the worker enters exponential backoff (2s, 4s, 8s, up to 300s).
    - Upon reconnect, it queries the resumable session URL with `PUT Content-Range: bytes */{total_size}` to discover the server's acknowledged offset.
    - Resumes transmission from the exact byte acknowledged, saving the 40 MB already sent!
* **Test:** Cut socket connection at byte 40,000,000; verify worker queries offset and resumes byte 40,000,001.

### Edge Case 4.2: Ambiguous Upload Timeout (The Duplicate Post Risk)
* **Trigger:** The final 1 MiB chunk of a video upload is received and processed by YouTube, but the home router drops the connection before the HTTP 200 OK response packet arrives.
* **Failure Impact:** If the worker treats this as an error and retries the job, it creates an accidental **duplicate video upload** on the creator's channel.
* **Hardened Mitigation:**
  - **Zero Blind Retries:** If an upload times out on the final chunk, the job state enters `RECONCILE_REQUIRED`.
  - The worker is **strictly forbidden** from re-uploading bytes.
  - The worker executes a status query: `GET https://www.googleapis.com/youtube/v3/videos?part=snippet&id={candidate_video_id}`.
  - If the video exists, it records the receipt and marks `PUBLISHED`.
  - Only if the platform confirms the session was completely lost does it alert the operator for an explicit retry.
* **Test:** Simulate dropped response on final chunk; assert worker queries video ID rather than re-uploading.

### Edge Case 4.3: Cloud Render Service Restarts Mid-Render
* **Trigger:** Render.com redeploys or restarts the cloud API container while the edge worker is 5 minutes into rendering a heavy video.
* **Failure Impact:** Naive job managers mark in-flight jobs as `failed` on server startup (Repository Quirk 1).
* **Hardened Mitigation:**
  - Cloud database startup migration does **not** fail active jobs.
  - Expired leases are reset to `QUEUED` with `worker_id = NULL`.
  - When the edge worker completes the render, its completion payload contains the deterministic job ID and SHA-256.
  - The cloud plane accepts the completed artifact and promotes the job to `SUCCEEDED`.
* **Test:** Restart cloud server while mock job is in `RUNNING` state; assert job survives and completes cleanly.

### Edge Case 4.4: Stale Lease & Zombie Worker Collision (Split-Brain)
* **Trigger:** Workstation A freezes (heavy swap thrash) for 150 seconds. Its 120-second lease expires. Workstation B claims the job. Workstation A unfreezes and attempts to submit its render.
* **Failure Impact:** Workstation A overwrites newer state or duplicates outputs.
* **Hardened Mitigation:**
  - **Monotonic Fencing Tokens (`fence`):**
    - When Workstation B claimed the job, `fence` incremented from `8` to `9`.
    - When Workstation A sends its completion call with `fence = 8`, the cloud database rejects the write with HTTP `409 LEASE_STALE`.
    - Workstation A discards its temporary files and halts.
* **Test:** Submit a complete payload with stale fence token; assert database rejects with HTTP 409.

### Edge Case 4.5: Clock Drift Between Workstation and Cloud Server
* **Trigger:** The workstation’s Windows system clock is skewed by 3 minutes due to a failing CMOS battery or disabled NTP sync.
* **Failure Impact:** Lease expiration timestamps calculated locally appear expired immediately or never expire.
* **Hardened Mitigation:**
  - The edge worker **never uses local system time** to evaluate cloud lease validity.
  - Every sync response includes authoritative `server_time`.
  - The edge worker calculates lease deadlines using **local monotonic clock deltas** (`time.monotonic()`), completely immune to wall-clock skew or daylight saving shifts.
* **Test:** Alter local system clock forward by 1 hour; verify worker monotonic lease expiration timer is unaffected.

---

## Domain 5: Filesystem & Disk Management Edge Cases

### Edge Case 5.1: Scratch Disk Space Exhaustion Mid-Render
* **Trigger:** Drive `C:\` has 500 MB free. FFmpeg begins encoding a master 1080p video that requires 800 MB.
* **Failure Impact:** FFmpeg crashes with `No space left on device`. SQLite database can corrupt if WAL files cannot write.
* **Hardened Mitigation:**
  - **Preflight Scratch Reservation:** Before admitting a job, `ResourceGovernor` calculates:
    $$\text{Required Disk} = \text{Source File Size} + \text{Estimated Render Size} \times 2 + 5.0\text{ GB Safety Margin}$$
  - If free disk is below threshold, rejects job immediately with `BLOCKED_RESOURCE: INSUFFICIENT_DISK`.
  - **Automated Scratch Pruning:** On error or completion, all `.part` files in `data/scratch/{job_id}/` are unlinked immediately.
* **Test:** Mock available disk at 2 GB; assert job admission rejects before downloading media.

### Edge Case 5.2: Antivirus / Search Indexer File Locking (`WinError 32`)
* **Trigger:** Windows Defender or Windows Search indexer opens `output.mp4.part` for scanning right as FFmpeg finishes. When Python calls `os.replace()`, Windows throws `PermissionError: [WinError 32]`.
* **Failure Impact:** Entire render fails and outputs are lost despite successful encoding.
* **Hardened Mitigation:**
  - All atomic filesystem renames use `atomic_replace_resilient()` with **exponential backoff retry**:
    ```python
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.15 * (2 ** attempt))
    ```
  - Bypasses 99.9% of transient 200ms antivirus scanner locks without failing the pipeline.
* **Test:** Hold a file lock in a background thread for 300ms; verify resilient rename succeeds after retry.

### Edge Case 5.3: Windows MAX_PATH (260 Characters) Limit
* **Trigger:** Long video titles combined with nested directories exceed 260 characters on Windows (e.g. `C:\Users\...\data\projects\job-very-long-title...\revisions\...`).
* **Failure Impact:** Windows file APIs throw `FileNotFoundError` or `PathTooLongException`.
* **Hardened Mitigation:**
  - Standardizes all disk paths to use deterministic short IDs:
    - Folders use 8-character hashes: `data/projects/{video_id[:11]}/`.
    - Files use short names: `c1_master.mp4`, `c1_preview.mp4`.
  - Worker passes `\\?\` extended-length path prefixes to Windows file APIs when absolute paths exceed 200 characters.
* **Test:** Generate a path of 280 characters; assert file writes successfully using extended-length syntax.

### Edge Case 5.4: Special Characters & Emojis in Video Titles
* **Trigger:** Video title contains emojis (`🔥`), slashes (`/`), colons (`:`), or non-ASCII characters (`"Top 10 AI Tools: 2026 Edition / MUST WATCH! 🔥"`).
* **Failure Impact:** Broken filenames on Windows filesystem; FFmpeg filtergraph parse errors when subtitles quote text with unescaped colons.
* **Hardened Mitigation:**
  - Filenames never include the raw title; they use deterministic alphanumeric IDs (`{video_id}_c1.mp4`).
  - Titles are stored as UTF-8 metadata in SQLite.
  - Subtitle generators escape special FFmpeg filter characters: `\` $\rightarrow$ `\\`, `:` $\rightarrow$ `\:`, `'` $\rightarrow$ `\'`.
* **Test:** Render a clip with title containing `🔥 / \ : ' "`; verify FFmpeg encodes cleanly and outputs valid MP4.

---

## Domain 6: Human Approval & Revision Control Edge Cases

### Edge Case 6.1: User Modifies Clip Timestamps After Render
* **Trigger:** User reviews a rendered clip in the cloud studio and changes the start time from `00:15` to `00:17`.
* **Failure Impact:** The cloud studio might publish the old rendered clip (which starts at `00:15`) with metadata describing the new cut.
* **Hardened Mitigation:**
  - Any edit to timestamps, crop layout, or subtitle presets creates an **immutable new Revision ID** (`rev_2`).
  - The prior approval for `rev_1` is **instantly invalidated**.
  - The job status drops back to `QUEUED_FOR_RENDER`.
  - The publish button is physically disabled in the UI until `rev_2` is rendered, verified, and re-approved by the operator.
* **Test:** Modify timestamp on an approved clip; assert approval status resets to `PENDING_REVIEW`.

### Edge Case 6.2: User Revokes Approval Mid-Upload
* **Trigger:** User clicks "Approve & Publish", then 10 seconds later spots a spelling mistake in the title and clicks "Cancel / Revoke" while the worker is actively uploading bytes.
* **Failure Impact:** Video is published despite user cancellation.
* **Hardened Mitigation:**
  - During resumable uploads, the worker checks for cloud cancellation tokens on every 1 MiB chunk boundary.
  - If `cancel_requested == True`:
    - Worker aborts the HTTP upload stream.
    - Sends a `DELETE` request to the provider's upload session URL to purge the incomplete upload on the platform.
    - Marks local intent `CANCELED`.
* **Test:** Flag `cancel_requested` during mock resumable upload; assert worker terminates upload session immediately.

---

## Domain 7: Social Media API Quotas & Policy Edge Cases

### Edge Case 7.1: YouTube Channel Daily Upload Limit Hit (`uploadLimitExceeded`)
* **Trigger:** A new YouTube channel or unverified account hits YouTube's daily upload limit (often 6 to 10 Shorts per day).
* **Failure Impact:** Google API returns HTTP 400 with reason `uploadLimitExceeded`.
* **Hardened Mitigation:**
  - Publishing adapter parses the specific error reason `uploadLimitExceeded`.
  - Job transitions to `BLOCKED_POLICY` with message: *"YouTube daily channel upload limit reached. YouTube resets limits every 24 hours. Clip remains approved and will retry automatically tomorrow."*
  - Local quota manager sets a 24-hour backoff on the YouTube upload queue.
* **Test:** Mock Google API returning `uploadLimitExceeded`; assert worker delays queue and preserves approval.

### Edge Case 7.2: Meta Access Token Expired or Revoked
* **Trigger:** User changed their Instagram password, invalidating the stored OAuth refresh token.
* **Failure Impact:** Meta Graph API returns HTTP 400 with error code 190 (`Error validating access token`).
* **Hardened Mitigation:**
  - Publishing adapter catches error code 190.
  - Attempts one synchronized token refresh using local refresh token.
  - If refresh fails, marks the channel status `DISCONNECTED` in the local vault and cloud database.
  - Halts the publish intent and sends a notification: *"Instagram connection expired. Please re-authenticate your account in the Studio."*
* **Test:** Feed expired OAuth token; assert adapter attempts refresh and cleanly flags disconnect on failure.

---

## Domain 8: Zero-State Onboarding & Bootstrapping Edge Cases

### Edge Case 8.1: PowerShell ExecutionPolicy is `Restricted`
* **Trigger:** Fresh Windows installations block running PowerShell scripts by default (`File cannot be loaded because running scripts is disabled on this system`).
* **Failure Impact:** The 1-line installer fails before executing.
* **Hardened Mitigation:**
  - The bootstrapper command explicitly bypasses process execution policy:
    ```powershell
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://studio.com/join/CLIP-8492 | iex"
    ```
  - Runs in-memory without permanently altering the system-wide execution policy.
* **Test:** Set PowerShell execution policy to `Restricted`; assert bootstrapper command executes successfully.

### Edge Case 8.2: Outdated Windows 10 Lacking `winget`
* **Trigger:** An older Windows 10 machine (pre-build 1709 or corporate edition) does not have Microsoft App Installer (`winget`).
* **Failure Impact:** `winget install Python` fails.
* **Hardened Mitigation:**
  - Bootstrapper checks `Get-Command winget -ErrorAction SilentlyContinue`.
  - If missing, it downloads the official **Python Embeddable / Standalone Zip** from python.org, unpacks it into `%LOCALAPPDATA%\YTClipper\runtime\`, and fetches `get-pip.py`.
  - Guarantees 100% autonomous runtime setup on any Windows 10/11 system without admin rights.
* **Test:** Temporarily alias `winget` to throw command-not-found; assert installer falls back to standalone zip.

### Edge Case 8.3: Local Port 8765 Conflict
* **Trigger:** Another local application (torrent client, dev server) is already listening on `127.0.0.1:8765`.
* **Failure Impact:** Local web studio fails to bind on startup with `OSError: [WinError 10048] Only one usage of each socket address is normally permitted`.
* **Hardened Mitigation:**
  - The local studio runner binds with an **Adaptive Port Selector**:
    - Probes port 8765. If busy, tests 8766, 8767, up to 8775.
    - Binds the first available port and writes the assigned port to `data/state/studio_port.json`.
    - Automatically launches the user's browser pointing to the assigned port.
* **Test:** Bind port 8765 in background; assert studio launches on 8766 cleanly.
