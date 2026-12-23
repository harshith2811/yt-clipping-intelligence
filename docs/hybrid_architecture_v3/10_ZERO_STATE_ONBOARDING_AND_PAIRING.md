# 10 — Zero-State Edge Onboarding & Pairing Architecture ("Bring Your Own Compute")

## 1. The Challenge: A Brand-New Laptop Has Nothing

When a user, team member, or agency editor wants to connect a new laptop or workstation to the clipping studio, that machine starts in a **Zero-State**:
- ❌ **No Python** (or an incompatible version).
- ❌ **No FFmpeg / ffprobe** in the system PATH.
- ❌ **No AI Model Weights** (Faster-Whisper, Silero VAD, YuNet ONNX).
- ❌ **Unknown Hardware:** Does it have an NVIDIA GPU? Intel Arc? Integrated graphics? How much VRAM?
- ❌ **No Cloud Credentials** or encryption keys.
- ❌ **No Background Daemon** or Windows Task Scheduler service.

> [!IMPORTANT]
> **The Goal:** A user clicks **"+ Connect New Compute Node"** in the web studio, copies a **Single One-Liner Link/Command**, pastes it into their terminal, and within **2 minutes** the laptop is 100% configured, hardware-profiled, paired, and ready to render without manual configuration.

---

## 2. The 3-Step Zero-Touch Onboarding Lifecycle

```mermaid
sequenceDiagram
    autonumber
    actor User as User on New Laptop
    participant Studio as Cloud Web Studio
    participant Cloud as Cloud API Facade
    participant Bootstrap as Local PowerShell Bootstrapper
    participant Hardware as Hardware & Model Engine

    User->>Studio: Clicks "+ Connect New Compute Node"
    Studio->>Cloud: POST /devices/pair/start (Generates 10-min Pairing Token)
    Cloud-->>Studio: Returns Pairing Code (e.g. CLIP-8492) & 1-Line Command
    Studio-->>User: Displays: irm https://studio.com/join/CLIP-8492 | iex

    User->>Bootstrap: Pastes command into PowerShell terminal
    Bootstrap->>Bootstrap: Auto-provisions portable Python 3.12 (or uv/winget)
    Bootstrap->>Bootstrap: Downloads bundled static ffmpeg.exe & ffprobe.exe
    Bootstrap->>Hardware: Runs `worker doctor` (inspects GPU, VRAM, NVENC)
    Hardware->>Hardware: Auto-selects profile: Balanced (CUDA) or Eco (CPU)
    Hardware->>Hardware: Downloads pinned Whisper & YuNet models with SHA-256 checks

    Bootstrap->>Cloud: POST /worker/pair/finish (Proof of possession + Hardware Profile)
    Cloud->>Cloud: Binds Device ID to Workspace with capability tags
    Cloud-->>Bootstrap: Issues permanent 256-bit Device Secret
    
    Bootstrap->>Bootstrap: Stores Secret in Windows Credential Manager
    Bootstrap->>Bootstrap: Registers in Windows Task Scheduler (Auto-Start)
    Bootstrap-->>User: Success! Opens local browser: "Connected & Ready"
```

---

## 3. The 1-Line Web Bootstrapper (`install.ps1`)

The cloud control plane serves an intelligent PowerShell bootstrapper at `https://api.yourstudio.com/join/{pairing_code}`:

```powershell
# One-liner execution:
irm https://api.yourstudio.com/join/CLIP-8492 | iex
```

### What `install.ps1` Executes Under the Hood:

```powershell
<#
  YT-Clipper Zero-Touch Edge Bootstrapper
  Automates 100% of the runtime environment setup on Windows.
#>
param (
    [string]$PairingCode = "CLIP-8492",
    [string]$ApiUrl = "https://api.yourstudio.com/api/v1"
)

$ErrorActionPreference = "Stop"
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "   YT-Clipper Studio — Autonomous Compute Node Installer  " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

$InstallDir = "$env:LOCALAPPDATA\YTClipper"
New-Item -ItemType Directory -Path "$InstallDir\bin", "$InstallDir\models", "$InstallDir\data" -Force | Out-Null

# Step 1: Ensure Python 3.11/3.12 is available
Write-Host "[1/6] Verifying Python Runtime..." -ForegroundColor Yellow
if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "  -> Python missing. Auto-installing standalone Python runtime via winget..." -ForegroundColor Gray
    winget install Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
}

# Step 2: Ensure static FFmpeg & FFprobe exist locally in bin/
Write-Host "[2/6] Verifying FFmpeg Hardware Media Engine..." -ForegroundColor Yellow
$FfmpegPath = "$InstallDir\bin\ffmpeg.exe"
if (-not (Test-Path $FfmpegPath)) {
    Write-Host "  -> Downloading bundled static FFmpeg binary (gyan.dev build)..." -ForegroundColor Gray
    $FfmpegZip = "$InstallDir\ffmpeg.zip"
    Invoke-WebRequest -Uri "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" -OutFile $FfmpegZip
    Expand-Archive -Path $FfmpegZip -DestinationPath "$InstallDir\temp_ffmpeg" -Force
    Get-ChildItem -Path "$InstallDir\temp_ffmpeg" -Recurse -Filter "ffmpeg.exe" | Copy-Item -Destination "$InstallDir\bin\"
    Get-ChildItem -Path "$InstallDir\temp_ffmpeg" -Recurse -Filter "ffprobe.exe" | Copy-Item -Destination "$InstallDir\bin\"
    Remove-Item "$InstallDir\temp_ffmpeg", $FfmpegZip -Recurse -Force
}
$env:Path = "$InstallDir\bin;" + $env:Path

# Step 3: Create Pinned Isolated Virtualenv
Write-Host "[3/6] Initializing Worker Virtual Environment..." -ForegroundColor Yellow
$VenvDir = "$InstallDir\venv"
if (-not (Test-Path "$VenvDir\Scripts\python.exe")) {
    python -m venv $VenvDir
    & "$VenvDir\Scripts\python.exe" -m pip install --upgrade pip
    & "$VenvDir\Scripts\python.exe" -m pip install yt-clipping-worker
}

# Step 4: Run Hardware Doctor & Auto-Configuration
Write-Host "[4/6] Inspecting Hardware & GPU Capabilities..." -ForegroundColor Yellow
& "$VenvDir\Scripts\python.exe" -m yt_clipping.worker doctor --auto-configure

# Step 5: Cryptographic Pairing Handshake
Write-Host "[5/6] Performing Cryptographic Pairing Handshake with Cloud..." -ForegroundColor Yellow
& "$VenvDir\Scripts\python.exe" -m yt_clipping.worker pair --code $PairingCode --api-url $ApiUrl

# Step 6: Register Windows Task Scheduler Auto-Start Service
Write-Host "[6/6] Registering Background Self-Healing Daemon..." -ForegroundColor Yellow
$Action = New-ScheduledTaskAction -Execute "$VenvDir\Scripts\python.exe" -Argument "-m yt_clipping.worker run" -WorkingDirectory $InstallDir
$TriggerBoot = New-ScheduledTaskTrigger -AtStartup
$TriggerLogon = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "YTClipperWorkerDaemon" -Action $Action -Trigger @($TriggerBoot, $TriggerLogon) -Settings $Settings -Force | Out-Null

Start-ScheduledTask -TaskName "YTClipperWorkerDaemon"
Write-Host "==========================================================" -ForegroundColor Green
Write-Host " [SUCCESS] Workstation Connected & Ready to Render!      " -ForegroundColor Green
Write-Host "==========================================================" -ForegroundColor Green
Start-Process "https://studio.yourstudio.com/devices"
```

---

## 4. Hardware Auto-Detection & Profile Allocation (`worker doctor`)

When a new machine runs `worker doctor`, it probes hardware and dynamically chooses the optimal execution profile:

```mermaid
flowchart TD
    Start[Probe System Hardware] --> GPU{NVIDIA GPU Detected?}
    GPU -- Yes --> VRAM{VRAM >= 4 GB & NVENC Operational?}
    VRAM -- Yes --> Bal[Assign Profile: BALANCED<br>Faster-Whisper CUDA FP16 + h264_nvenc]
    VRAM -- No --> LowVRAM[Assign Profile: HYBRID-LOW-VRAM<br>Whisper INT8 CPU + h264_nvenc Encode]
    GPU -- No --> CPU{CPU Cores >= 4?}
    CPU -- Yes --> Eco[Assign Profile: ECO-CPU<br>Whisper INT8 CPU + libx264 fast]
    CPU -- No --> Min[Assign Profile: MINIMAL<br>Lightweight 720p Only]
```

### Supported Hardware Profiles

| Hardware Detected | Profile Assigned | ASR Engine | Face Tracking | Video Encoder |
|---|---|---|---|---|
| **NVIDIA GTX 1650 / RTX (4GB+ VRAM)** | `balanced` | Faster-Whisper GPU (`small` / float16) | OpenCV YuNet on CPU | `h264_nvenc` (180–240 FPS) |
| **NVIDIA MX Series / 2GB VRAM** | `hybrid_low_vram` | Faster-Whisper CPU (`base` / INT8) | OpenCV YuNet on CPU | `h264_nvenc` (120–180 FPS) |
| **Intel Core i5/i7 (No NVIDIA GPU)** | `eco_cpu` | Faster-Whisper CPU (`base` / INT8) | OpenCV YuNet on CPU | `libx264` (35–50 FPS) |
| **Apple Silicon (M1/M2/M3 Mac)** | `apple_silicon` | Whisper.cpp / PyTorch MPS | OpenCV YuNet on CPU | `h264_videotoolbox` (Hardware) |
| **Linux Homelab / Server (CPU)** | `linux_cpu` | Faster-Whisper CPU (`base` / INT8) | OpenCV YuNet on CPU | `libx264` (Multi-threaded) |

---

## 5. Automated AI Model Provisioning & Integrity Verification

A fresh machine has zero model files. During setup, the worker downloads only the models required by its assigned profile:

1. **Faster-Whisper Weights (`small-int8` or `base-int8`):**
   - Downloaded from HuggingFace official repositories (~150 MB).
   - Stored in `%LOCALAPPDATA%\YTClipper\models\faster-whisper\`.
2. **OpenCV YuNet Face Detector (`face_detection_yunet_2023mar.onnx`):**
   - Lightweight model (~335 KB).
   - Stored in `%LOCALAPPDATA%\YTClipper\models\yunet\`.
3. **Silero VAD (`silero_vad.onnx`):**
   - Ultra-lightweight voice activity detector (~1.8 MB).
4. **Integrity Check:**
   - Every model is verified against an immutable hardcoded **SHA-256 hash** before execution.
   - If a file is corrupted, it is automatically re-downloaded.

---

## 6. Cryptographic Pairing Handshake (`POST /worker/pair/finish`)

To ensure that rogue machines cannot steal jobs or tamper with the workspace:
1. **The Challenge:** The cloud creates an ephemeral pairing session with a random 6-character code (e.g. `CLIP-8492`, TTL = 10 minutes).
2. **The Exchange:**
   - The new workstation generates an internal **Ed25519 asymmetric keypair** locally.
   - It sends its public key and hardware profile to the cloud:
     ```json
     POST /api/v1/worker/pair/finish
     {
       "pairing_code": "CLIP-8492",
       "public_key": "MCowBQYDK2VwAyEA...",
       "hostname": "DESKTOP-NEW-WORKSTATION",
       "hardware_profile": {
         "os": "Windows 11",
         "cpu": "Intel Core i7-12700H",
         "ram_gb": 16.0,
         "gpu_name": "NVIDIA GeForce RTX 3060 Laptop GPU",
         "vram_mb": 6144,
         "encoder_supported": "h264_nvenc"
       }
     }
     ```
3. **The Grant:**
   - Cloud verifies the code, invalidates it (single-use), and generates a cryptographically random **256-bit Device Token**.
   - Cloud encrypts the token to the workstation's public key and returns it.
4. **Vault Storage:**
   - The worker decrypts the token and stores it in the **Windows Credential Manager** under `YTClipper/DeviceToken`.
   - The token is never written to plaintext `.env` files or logs.
5. **Immediate Sync:**
   - The worker starts its Realtime WebSocket and HTTPS sync loop, appearing immediately on the cloud studio's **Devices Dashboard** with a live green indicator: **Online (RTX 3060 - 6GB VRAM)**.
