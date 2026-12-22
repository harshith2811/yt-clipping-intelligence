"""Onboarding: ``GET /join/{code}`` serves the installer, ``GET /dist/{file}`` the pinned packages.

Nothing is installed by bare name. The three first-party wheels are built into this image
and delivered with their SHA-256; every third-party dependency is hash-locked; Python and
FFmpeg are pinned to immutable releases. Any mismatch or failing command stops the script.
"""

from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse

from ytc_protocol.worker_protocol import PAIRING_CODE_PATTERN

from ..deps import client_ip, enforce, limiters_of, settings_of
from ..errors import ApiError, ApiErrorCode, not_found

router = APIRouter(tags=["onboarding"])
_CODE_RE = re.compile(PAIRING_CODE_PATTERN)
_URL_RE = re.compile(r"^https?://[A-Za-z0-9.:_/-]+$")

LOCK_FILE = "edge-windows-py311.lock"
#: Install order matters: each wheel is installed with --no-deps after the locked dependencies.
WHEELS = ("ytc_protocol", "ytc_edge", "ytc_backends")

# Official CPython NuGet package (full stdlib incl. venv/pip, unlike the embeddable zip).
# Verified against the SHA-512 in NuGet's registration catalog.
PYTHON_URL = "https://api.nuget.org/v3-flatcontainer/python/3.11.9/python.3.11.9.nupkg"
PYTHON_SHA256 = "9283876d58c017e0e846f95b490da3bca0fc0a6ee1134b2870677cfb7eec3c67"
# Immutable GitHub release; verified against microsoft/winget-pkgs.
FFMPEG_URL = "https://github.com/GyanD/codexffmpeg/releases/download/7.1/ffmpeg-7.1-essentials_build.zip"
FFMPEG_SHA256 = "fa7d4d7e795db0e2503f49f105f46ed5852386f0cfdd819899be3b65ebde24fc"


@lru_cache(maxsize=4)
def dist_manifest(dist_dir: str) -> Optional[dict[str, str]]:
    """{file name: sha256} for the installer payload, or ``None`` if this image ships without one."""
    root = Path(dist_dir)
    files = [root / LOCK_FILE]
    for name in WHEELS:
        found = sorted(root.glob(f"{name}-*.whl"))
        if len(found) != 1:
            return None
        files.append(found[0])
    if not files[0].is_file():
        return None
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}


_SCRIPT = r"""# YT-Clipper edge node installer. Every download is hash-verified; any failure stops the install.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Code = '@@CODE@@'
$ApiUrl = '@@API@@'
$Base = Join-Path $env:LOCALAPPDATA 'YTClipper'
$Bin = Join-Path $Base 'bin'
$Data = Join-Path $Base 'data'
$Venv = Join-Path $Base 'venv'
$Cache = Join-Path $Base 'installer'
New-Item -ItemType Directory -Force -Path $Base, $Bin, $Data, $Cache | Out-Null

function Get-Verified([string]$Url, [string]$Name, [string]$Sha256) {
    $Path = Join-Path $Cache $Name
    if (-not (Test-Path $Path) -or (Get-FileHash $Path -Algorithm SHA256).Hash -ne $Sha256) {
        Write-Host "    downloading $Name"
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Path
        $Actual = (Get-FileHash $Path -Algorithm SHA256).Hash
        if ($Actual -ne $Sha256) {
            Remove-Item $Path -Force
            throw "Checksum mismatch for ${Name}: expected $Sha256, got $Actual"
        }
    }
    return $Path
}

function Invoke-Checked([string]$What, [string]$Exe, [string[]]$Arguments) {
    # Native tools write progress to stderr; only the exit code decides success.
    $Previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Exe @Arguments 2>&1 | ForEach-Object { Write-Host "    $_" } } finally { $ErrorActionPreference = $Previous }
    if ($LASTEXITCODE -ne 0) { throw "$What failed with exit code $LASTEXITCODE" }
}

Write-Host '>>> [1/6] Python runtime' -ForegroundColor Cyan
$Python = Join-Path $Bin 'python-3.11.9\tools\python.exe'
if (-not (Test-Path $Python)) {
    $Zip = Get-Verified '@@PYTHON_URL@@' 'python-3.11.9.zip' '@@PYTHON_SHA@@'
    Expand-Archive -Path $Zip -DestinationPath (Join-Path $Bin 'python-3.11.9') -Force
}

Write-Host '>>> [2/6] FFmpeg' -ForegroundColor Cyan
if (-not (Test-Path (Join-Path $Bin 'ffmpeg-7.1-essentials_build\bin\ffprobe.exe'))) {
    $Zip = Get-Verified '@@FFMPEG_URL@@' 'ffmpeg-7.1.zip' '@@FFMPEG_SHA@@'
    Expand-Archive -Path $Zip -DestinationPath $Bin -Force
}

Write-Host '>>> [3/6] Virtual environment' -ForegroundColor Cyan
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
if (-not (Test-Path $VenvPython)) { Invoke-Checked 'Creating the virtual environment' $Python @('-m', 'venv', $Venv) }

Write-Host '>>> [4/6] Packages (hash-locked)' -ForegroundColor Cyan
$Lock = Get-Verified "$ApiUrl/dist/@@LOCK@@" '@@LOCK@@' '@@LOCK_SHA@@'
Invoke-Checked 'Installing dependencies' $VenvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '--only-binary=:all:', '--require-hashes', '-r', $Lock)
$Wheels = @()
@@WHEELS@@
Invoke-Checked 'Installing YT-Clipper' $VenvPython (@('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '--no-deps', '--no-index', '--force-reinstall') + $Wheels)

Write-Host '>>> [5/6] Hardware check and pairing' -ForegroundColor Cyan
Invoke-Checked 'Hardware doctor' $VenvPython @('-m', 'ytc_edge', 'doctor', '--api-url', $ApiUrl)
Invoke-Checked 'Pairing' $VenvPython @('-m', 'ytc_edge', 'pair', '--code', $Code, '--api-url', $ApiUrl)  # ytc-edge pair

Write-Host '>>> [6/6] Background service' -ForegroundColor Cyan
if ($env:YTC_INSTALL_SKIP_SERVICE -ne '1') {
    $Identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $Elevated = (New-Object Security.Principal.WindowsPrincipal $Identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $Pythonw = Join-Path $Venv 'Scripts\pythonw.exe'
    $Action = New-ScheduledTaskAction -Execute $Pythonw -Argument '-m ytc_edge run' -WorkingDirectory $Base
    $Triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $Identity.Name)
    # An AtStartup trigger can only be registered from an elevated shell.
    if ($Elevated) { $Triggers += New-ScheduledTaskTrigger -AtStartup }
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
    try {
        Register-ScheduledTask -TaskName 'YTClipperEdgeWorker' -Action $Action -Trigger $Triggers -Settings $Settings -Force | Out-Null
        Start-ScheduledTask -TaskName 'YTClipperEdgeWorker'
    } catch {
        Write-Warning "Task Scheduler refused ($($_.Exception.Message)). Using a per-user startup entry instead: no automatic restart after a crash."
        Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'YTClipperEdgeWorker' -Value "`"$Pythonw`" -m ytc_edge run"
        Start-Process -FilePath $Pythonw -ArgumentList '-m', 'ytc_edge', 'run' -WorkingDirectory $Base
    }
}
Write-Host 'YT-Clipper edge node is installed and paired.' -ForegroundColor Green
"""


def generate_install_script(api_url: str, code: str, manifest: dict[str, str]) -> str:
    if not _CODE_RE.match(code) or not _URL_RE.match(api_url):
        raise ValueError("unsafe installer parameter")  # both are embedded in a script
    wheel_lines = "\n".join(
        f"$Wheels += Get-Verified \"$ApiUrl/dist/{name}\" '{name}' '{sha}'"
        for wheel in WHEELS for name, sha in manifest.items() if name.startswith(f"{wheel}-")
    )
    script = _SCRIPT
    for key, value in {
        "CODE": code, "API": api_url, "PYTHON_URL": PYTHON_URL, "PYTHON_SHA": PYTHON_SHA256, "FFMPEG_URL": FFMPEG_URL,
        "FFMPEG_SHA": FFMPEG_SHA256, "LOCK": LOCK_FILE, "LOCK_SHA": manifest[LOCK_FILE], "WHEELS": wheel_lines,
    }.items():
        script = script.replace(f"@@{key}@@", value)
    return script


def _manifest(request: Request) -> dict[str, str]:
    manifest = dist_manifest(settings_of(request).dist_dir)
    if manifest is None:
        raise ApiError(503, ApiErrorCode.INSTALLER_UNAVAILABLE, "This deployment was built without the installer payload")
    return manifest


@router.get("/join/{code}")
async def get_join_script(code: str, request: Request) -> PlainTextResponse:
    """Serve the 1-line PowerShell installer for edge onboarding. Does not consume the code."""
    enforce(limiters_of(request).join_ip, client_ip(request))
    if not _CODE_RE.match(code):
        raise ApiError(400, ApiErrorCode.PAIRING_CODE_INVALID, "Invalid pairing code format")
    script = generate_install_script(settings_of(request).public_api_base_url, code, _manifest(request))
    return PlainTextResponse(script, media_type="text/plain; charset=utf-8")


@router.get("/dist/{filename}")
async def get_dist_file(filename: str, request: Request) -> FileResponse:
    """Serve one installer payload file. Only names in the manifest exist."""
    enforce(limiters_of(request).join_ip, client_ip(request))
    if filename not in _manifest(request):
        raise not_found("File not found")
    return FileResponse(Path(settings_of(request).dist_dir) / filename, media_type="application/octet-stream")
