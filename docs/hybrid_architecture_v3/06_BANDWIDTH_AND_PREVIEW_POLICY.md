# 06 — Bandwidth Accounting, Network Governor & Preview Policy (V3.1 Hardened)

## 1. The Zero-Cloud-Relay Network Strategy

A primary failure mode of naive cloud clipping platforms is routing multi-gigabyte raw video files through cloud API servers, leading to **gigantic bandwidth egress bills** and memory exhaustion.

Architecture V3.1 establishes a strict **Zero-Cloud-Relay Policy**:
- **Raw Video Bytes:** Streamed directly from authorized sources to the local edge workstation. Never touch Render or Supabase.
- **Rendered High-Bitrate Media:** Uploaded directly from the workstation's residential connection to social platforms. Never passes through Render.
- **Cloud Control Plane Traffic:** Restricted to lightweight JSON metadata (KB scale, not GB scale).

---

## 2. Remote Preview Policy: Crisp 720p Micro-Proxies (<1.5 MB)

Previous architectures produced blurry 360p video that looked pixelated on modern smartphone screens. Architecture V3.1 upgrades the preview pipeline to **720p Micro-Proxies**:

### 2.1 The 720p Micro-Proxy Specification
- **Resolution:** 720×1280 (True 9:16 HD).
- **Framerate:** 24 fps (cinematic cadence).
- **Video Bitrate:** 260 kbps (H.264 CRF 25 with `preset=fast`, `-movflags +faststart`).
- **Audio Bitrate:** 48 kbps AAC stereo.
- **Resulting File Size:** **~1.5 MB for a 45-second clip**!

```bash
ffmpeg -y -i output_1080p.mp4 \
  -vf "scale=720:1280" \
  -c:v libx264 -preset fast -crf 25 -pix_fmt yuv420p \
  -c:a aac -b:a 48k \
  -movflags +faststart \
  preview_720p.mp4
```

### 2.2 The Zero-Bandwidth Interactive Transcript Fallback
If the workspace approaches 80% of its Supabase monthly egress allowance (4 GB out of 5 GB):
1. The web studio automatically engages **Interactive Transcript Mode**.
2. Instead of streaming video, the browser downloads:
   - A crisp **30 KB WebP poster image** of the clip's hook frame.
   - The word-level subtitle timestamp JSON (~4 KB).
3. The Next.js Studio animates the dynamic subtitles, word-by-word, directly on top of the poster image, synchronized to the audio track.
4. Reviewers verify hook alignment, spelling, and pacing with **zero video streaming bandwidth**.

---

## 3. Automated 24-Hour Cloud Storage Pruning

To keep Supabase Storage permanently within its 1 GB free allocation:
1. Every preview proxy is uploaded with metadata: `uploaded_at: ISO8601`.
2. A lightweight background pruner runs every 6 hours (via edge sync or Supabase pg_cron):
   ```sql
   DELETE FROM storage.objects 
   WHERE bucket_id = 'previews' 
     AND created_at < now() - interval '24 hours';
   ```
3. Even during peak output (e.g. 30 preview clips generated in a day), the total storage consumed is only:
   $$30 \text{ clips} \times 1.5\text{ MB} = 45\text{ MB} \quad (\text{only 4.5\% of the 1 GB free limit!})$$

---

## 4. The Worked Monthly Bandwidth Budget (100 Source Videos)

To prove that the platform operates permanently within free-tier limits, consider an intense production workload:
- **100 long-form source videos** processed per month.
- **3 viral clips** generated per source video (total 300 Short clips).
- **45 seconds** average duration per Short.
- **1080x1920 @ 30fps** master export (3.0 Mbps video + 128 kbps audio).

```mermaid
pie title Monthly Edge Internet Consumption (100 Videos)
    "Publishing Uploads (3 Platforms)" : 15.84
    "Selected Video Downloads" : 3.375
    "Remote 720p Previews" : 0.450
    "Audio Track Downloads" : 0.480
    "Cloud Sync Metadata" : 0.072
```

### Detailed Monthly Accounting Table

| Operation Flow | Data Size Per Video | Monthly Total (100 Sources) | Free-Tier Capacity | Margin of Safety |
|---|---|---|---|---|
| **Audio-First Downloads** | 4.8 MB (mono audio) | **0.48 GB** (Edge Download) | Unlimited (Home ISP) | 100% Safe |
| **Selected Video Downloads** | 33.75 MB (3 x 45s chunks) | **3.375 GB** (Edge Download) | Unlimited (Home ISP) | 100% Safe |
| *Full Source Fallback (if range fails)* | *150 MB (10-min video)* | *15.0 GB (Edge Download)* | *Unlimited (Home ISP)* | *Manageable* |
| **Master Renders (Local SSD)** | 52.8 MB (3 x 1080p clips) | **5.28 GB** (Local Disk) | Local NVMe SSD | 100% Safe |
| **Social Uploads (3 Platforms)** | 158.4 MB (3 clips x 3 platforms)| **15.84 GB** (Edge Upload) | Unlimited (Home ISP) | 100% Safe |
| **Optional 720p Cloud Previews** | 4.5 MB (3 x 1.5 MB proxy) | **0.45 GB** (Supabase Storage)| 1.0 GB Free Storage | **55% Headroom** |
| **Remote Preview Streaming** | 9.0 MB (2 plays / clip) | **0.90 GB** (Supabase Egress) | 5.0 GB Free Egress | **82% Headroom** |
| **Render API Control Sync** | ~720 KB (daily syncs) | **0.072 GB** (Render Bandwidth) | 5.0 GB Free Bandwidth| **98.5% Headroom** |

---

## 5. The Network Governor & Token-Bucket Byte Pacing

```python
class NetworkGovernor:
    """
    Applies token-bucket pacing and rolling EWMA throughput estimates
    to ensure background video processing never disrupts gaming or calls.
    """
    def __init__(self, profile: str = "balanced"):
        self.download_limit_bytes = 512 * 1024  # 512 KB/s (Balanced)
        self.upload_limit_bytes = 256 * 1024    # 256 KB/s (Balanced)
        self.active_streams = 0
```

| Governor Profile | Max Bulk Download | Max Bulk Upload | Target Environment |
|---|---|---|---|
| **Metered / Eco** | 128 KiB/s (~1.0 Mbps) | 64 KiB/s (~0.5 Mbps) | Mobile hotspots, capped 4G/5G connections |
| **Balanced (Default)** | 512 KiB/s (~4.2 Mbps) | 256 KiB/s (~2.1 Mbps) | Standard residential broadband (50–100 Mbps) |
| **Unrestricted** | Host Max | Host Max | Dedicated studio fiber connections (100+ Mbps) |
