# 02 — Edge Data Plane & GPU Pipeline (V3.1 Hardened)

## 1. The Stage Lifecycle Contract

The edge compute engine processes media through a deterministic, staged lifecycle. Each stage:
1. Reads its input manifest from the local database or prior checkpoint.
2. Performs an admission check against the **Resource Governor** (memory, VRAM, disk, power).
3. Writes intermediate results to atomic temporary files (`.part`).
4. Validates the output (codecs, checksums, non-empty bounds).
5. Atomically renames the file (with transient antivirus retry) and commits a stage checkpoint to SQLite.

```mermaid
flowchart LR
    A[1. Probe] --> B[2. Audio Ingest]
    B --> C[3. ASR & VAD]
    C --> D[4. Rank & Score]
    D --> E[5. Clip Selection]
    E --> F[6. Video Acquisition]
    F --> G[7. Face Tracking]
    G --> H[8. FFmpeg NVENC]
    H --> I[9. QA Verification]
    I --> J[10. 720p Proxy / Publish]
```

---

## 2. Decoupled 3-Domain Hardware Pipelining (2.5x Throughput Boost)

In naive single-job execution, the GPU sits idle while downloading, and the network sits idle while rendering. Running jobs concurrently in the same process causes CUDA OOM crashes on a 4 GB card.

Architecture V3.1 resolves this through **Decoupled 3-Domain Pipelining**:
- **Domain A (Network I/O):** Audio stream fetching and selective video range downloads.
- **Domain B (Compute / Tensor):** Faster-Whisper ASR running in an isolated, sequential subprocess.
- **Domain C (Dedicated Hardware ASIC):** FFmpeg NVENC using dedicated silicon without touching CUDA tensor cores.

```
Time ─────────────────────────────────────────────────────────────────────────────►
Job 1: [ Download Audio ] ──► [ ASR & Score ] ──► [ NVENC Render ] ──► [ Publish Upload ]
Job 2:                        [ Download Audio ] ──► [ ASR & Score ] ──► [ NVENC Render ]
Job 3:                                               [ Download Audio ] ──► [ ASR & Score ]
```

### Why This Is 100% VRAM-Safe:
1. While **Job 1** encodes on the dedicated NVENC silicon ASIC, **Job 2** downloads audio over the network (consuming zero VRAM).
2. Faster-Whisper for **Job 2** runs only *after* Job 1's ASR subprocess has exited and freed its memory.
3. The GPU is kept at peak efficiency while VRAM consumption never exceeds **2.2 GB**.

---

## 3. The 4 GB VRAM Reality & Subprocess Isolation

### 3.1 The Hardware Constraint
The reference edge machine has an **NVIDIA GeForce GTX 1650 (4 GB GDDR6 VRAM)**. In a typical desktop environment:
- Windows DWM (Desktop Window Manager) and browser consume ~0.8–1.2 GB VRAM.
- Available free VRAM is approximately **2.8–3.2 GB**.

### 3.2 The CTranslate2 Memory Trap
- Faster-Whisper does **not** run on native PyTorch; it runs on **CTranslate2** (a custom C++ inference engine).
- Standard PyTorch commands like `torch.cuda.empty_cache()` and `gc.collect()` do **not** release CTranslate2's internal CUDA memory pool back to the operating system.
- If Faster-Whisper remains initialized in the main process, ~1.5 GB VRAM is permanently held. When FFmpeg NVENC or YuNet starts, the system crashes with CUDA Out-Of-Memory (OOM).

### 3.3 The Isolated Subprocess Solution
Architecture V3.1 enforces an **isolated subprocess lifecycle** for GPU stages:

```
[Worker Supervisor Process] (RAM: ~80 MB, VRAM: 0 MB)
            │
            ├─► Spawns Subprocess: `python -m yt_clipping.intelligence.asr_runner`
            │     └─ Allocates 1.4 GB VRAM for Faster-Whisper
            │     └─ Transcribes audio & writes transcript.json to disk
            │     └─ Subprocess exits cleanly (OS forces 100% VRAM release)
            │
            ├─► Supervisor verifies VRAM is free (~3.0 GB available)
            │
            ├─► Spawns YuNet ONNX (Runs on CPU with OpenCV DNN)
            │     └─ Analyzes face landmarks, calculates crop trajectory
            │
            └─► Spawns FFmpeg Subprocess
                  └─ Allocates dedicated Turing NVENC hardware ASIC
                  └─ Encodes 1080x1920 @ 30fps at 200+ FPS with zero VRAM contention
```

---

## 4. Audio-First Selective Acquisition: The 95% Bandwidth Saver

In naive video clipping systems, downloading a 60-minute 1080p source video consumes **~1,800 MB (1.8 GB)** before a single highlight is even evaluated.

Architecture V3.1 enforces an **Audio-First Acquisition Strategy**:
1. **Audio Track Extraction:**
   - Streams only the audio track (Opus/M4A at 64–128 kbps).
   - A 60-minute audio track is only **~30–45 MB** (a 97.5% bandwidth reduction).
2. **Analysis & Ranking on Audio Alone:**
   - Faster-Whisper transcribes the 45 MB audio track.
   - Text heuristics and audio energy analysis pinpoint the top 3 highlight moments (e.g. Clip 1: 04:15–05:00, Clip 2: 18:20–19:05, Clip 3: 42:10–42:55).
3. **Targeted Video Segment Retrieval:**
   - The edge worker issues HTTP Range requests to fetch only the required video chunks (with 2-second keyframe buffers).
   - Total video bytes downloaded: 3 clips × 45 seconds = 135 seconds of 1080p video (~45 MB).
4. **Total Bandwidth Consumed:** 45 MB (audio) + 45 MB (clips) = **90 MB**, compared to 1,800 MB.

---

## 5. Smart 720p 1.5MB Micro-Proxy Video Encoding

Rather than generating grainy 360p previews, V3.1 introduces high-density **720p Micro-Proxies**:
- **Target Resolution:** 720×1280 (9:16 HD).
- **Framerate:** 24 fps.
- **Encoder Settings:** H.264 CRF 25 with `preset=fast`, `-movflags +faststart`.
- **Audio:** 48 kbps AAC stereo.
- **Resulting File Size:** **~1.5 MB for a 45-second clip**!

```bash
ffmpeg -y -i output_1080p.mp4 \
  -vf "scale=720:1280" \
  -c:v libx264 -preset fast -crf 25 -pix_fmt yuv420p \
  -c:a aac -b:a 48k \
  -movflags +faststart \
  preview_720p.mp4
```

This delivers a pin-sharp playback experience on OLED iPhone and Android screens while using negligible cloud storage and bandwidth.

---

## 6. Resource Governor Profiles & Admission Gatekeeper

Before any processing stage is scheduled, the worker evaluates admission criteria:

| Metric / Check | Eco Profile | Balanced Profile (Reference Host) | Performance Profile |
|---|---|---|---|
| **Available Host RAM** | $\ge 2.0\text{ GB}$ | $\ge 4.0\text{ GB}$ | $\ge 6.0\text{ GB}$ |
| **Available VRAM** | CPU-Only Mode | $\ge 2.2\text{ GB}$ (reserves 1 GB for OS) | Measured peak |
| **Max Concurrent Heavy Stages** | 1 | 1 | 1 |
| **FFmpeg CPU Threads** | 2 | 4 | 8 |
| **YuNet Sampling Rate** | 2 fps | 4 fps | 8 fps |
| **Output Target** | 720×1280 @ 30fps | 1080×1920 @ 30fps | 1080×1920 @ 60fps |
| **Min Free Scratch Disk** | $\ge 5.0\text{ GB}$ | $\ge 10.0\text{ GB}$ | $\ge 20.0\text{ GB}$ |

If free memory drops below threshold or thermal throttling is detected, the stage is paused, returning the job to `BLOCKED_RESOURCE` until system headroom recovers.
