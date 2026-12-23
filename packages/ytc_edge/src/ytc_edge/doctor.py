"""Hardware Auto-Doctor and Environment Diagnostics (Architecture V3.1, §6 Phase 5).

Probes AVX2, NVIDIA NVENC Turing/Ampere ASIC capabilities, CUDA driver,
VRAM limits, disk space, and network reachability of the control plane.
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ytc_protocol.worker_protocol import HardwareProfile, VideoEncoder, WorkerProfile

logger = logging.getLogger("ytc.edge.doctor")


def probe_avx2() -> bool:
    """Detect if CPU supports AVX2 instructions."""
    try:
        # Check platform
        if sys.platform == "win32":
            # Can run a small ctypes / wmic or python instruction
            import ctypes

            # PF_AVX2_INSTRUCTIONS_AVAILABLE
            return bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))
        elif sys.platform == "linux":
            with open("/proc/cpuinfo", "r") as f:
                return "avx2" in f.read().lower()
        return False
    except Exception:
        return False


def probe_nvidia_gpu() -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Probe GPU name, total VRAM (MB), and CUDA driver via nvidia-smi."""
    if not shutil.which("nvidia-smi"):
        return None, None, None
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if lines:
            parts = [p.strip() for p in lines[0].split(",")]
            name = parts[0]
            vram_mb = int(parts[1]) if len(parts) > 1 else None
            driver = parts[2] if len(parts) > 2 else None
            return name, vram_mb, driver
    except Exception as exc:
        logger.debug("nvidia-smi probe error: %s", exc)
    return None, None, None


def probe_encoder() -> VideoEncoder:
    """Detect hardware encoder by attempting a 1-second test render."""
    if shutil.which("ffmpeg"):
        # Test NVENC first if NVIDIA GPU is present
        try:
            res = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=30",
                 "-c:v", "h264_nvenc", "-f", "null", "-"],
                capture_output=True, timeout=5,
            )
            if res.returncode == 0:
                return VideoEncoder.H264_NVENC
        except Exception:
            pass

        # Test Apple Silicon VideoToolbox
        if sys.platform == "darwin":
            try:
                res = subprocess.run(
                    ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=30",
                     "-c:v", "h264_videotoolbox", "-f", "null", "-"],
                    capture_output=True, timeout=5,
                )
                if res.returncode == 0:
                    return VideoEncoder.H264_VIDEOTOOLBOX
            except Exception:
                pass

        # Test Intel QSV
        try:
            res = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=30",
                 "-c:v", "h264_qsv", "-f", "null", "-"],
                capture_output=True, timeout=5,
            )
            if res.returncode == 0:
                return VideoEncoder.H264_QSV
        except Exception:
            pass

    return VideoEncoder.LIBX264


def get_hardware_profile() -> HardwareProfile:
    """Construct full HardwareProfile for wire handshake."""
    gpu_name, vram_mb, driver = probe_nvidia_gpu()
    encoder = probe_encoder()

    import psutil
    ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)
    threads = psutil.cpu_count(logical=True)
    free_disk = round(shutil.disk_usage(Path.home()).free / (1024**3), 1)

    return HardwareProfile(
        os=f"{platform.system()} {platform.release()}",
        cpu=platform.processor() or "x86_64",
        cpu_threads=threads,
        ram_gb=ram_gb,
        gpu_name=gpu_name,
        vram_mb=vram_mb,
        cuda_driver=driver,
        avx2=probe_avx2(),
        encoder_supported=encoder,
        free_disk_gb=free_disk,
    )


def pick_profile(hw: HardwareProfile) -> WorkerProfile:
    """Evaluate workstation hardware capabilities and assign the optimal execution profile."""
    if sys.platform == "darwin" and platform.machine() in ("arm64", "aarch64"):
        return WorkerProfile.APPLE_SILICON

    if hw.gpu_name and hw.encoder_supported == VideoEncoder.H264_NVENC:
        if (hw.vram_mb or 0) >= 3800:  # same threshold as the cloud's assign_profile
            return WorkerProfile.BALANCED
        return WorkerProfile.HYBRID_LOW_VRAM

    if sys.platform.startswith("linux"):
        return WorkerProfile.LINUX_CPU

    if hw.avx2 and (hw.cpu_threads or 1) >= 4:
        return WorkerProfile.ECO_CPU

    return WorkerProfile.MINIMAL


def diagnose(api_url: Optional[str] = None) -> Dict[str, Any]:
    """Run full hardware and network diagnostic."""
    hw = get_hardware_profile()
    profile = pick_profile(hw)

    actions: List[str] = []
    if hw.encoder_supported == VideoEncoder.H264_NVENC:
        actions.append("Hardware NVENC active; GPU pipeline domains serialized to protect VRAM.")
    else:
        actions.append("Using software libx264/CPU fallback. For faster exports, an NVIDIA GPU is recommended.")

    if hw.free_disk_gb < 15.0:
        actions.append(f"WARNING: Disk space low ({hw.free_disk_gb} GB free). Minimum 15 GB recommended.")
    else:
        actions.append(f"Disk space OK ({hw.free_disk_gb} GB free).")

    report: Dict[str, Any] = {
        "os": hw.os,
        "cpu": hw.cpu,
        "threads": hw.cpu_threads,
        "ram_gb": hw.ram_gb,
        "gpu": hw.gpu_name or "None",
        "vram_mb": hw.vram_mb or 0,
        "encoder": hw.encoder_supported.value,
        "free_disk_gb": hw.free_disk_gb,
        "avx2": hw.avx2,
        "assigned_profile": profile.value,
        "recommendations": actions,
    }

    if api_url:
        try:
            resp = httpx.get(f"{api_url.rstrip('/')}/api/v1/health", timeout=5.0)
            report["api_reachable"] = resp.status_code == 200
            if resp.status_code == 200:
                actions.append(f"Connected to control plane at {api_url}.")
            else:
                actions.append(f"Control plane returned HTTP {resp.status_code}.")
        except Exception as exc:
            report["api_reachable"] = False
            report["api_error"] = str(exc)
            actions.append(f"Could not reach control plane at {api_url}: {exc}")

    return report
