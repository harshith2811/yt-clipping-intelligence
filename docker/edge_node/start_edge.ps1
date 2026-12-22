param(
    [Parameter(Mandatory=$false)]
    [string]$CloudApiUrl = "http://localhost:8000",
    [Parameter(Mandatory=$false)]
    [string]$PairingCode = ""
)

$env:CLOUD_API_URL = $CloudApiUrl
if ($PairingCode) {
    $env:PAIRING_CODE = $PairingCode
}

Write-Host "Building and starting YTC Standalone Edge Worker Container..." -ForegroundColor Cyan
docker compose up --build -d
Write-Host "Worker container started! Stream logs with: docker compose logs -f" -ForegroundColor Green
