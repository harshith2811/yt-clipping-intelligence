# Standalone Dockerized Edge Node

This folder provides a completely independent, containerized worker node for the YTC Local-First Hybrid Architecture. It can run on:
- Any Linux host, VM, or WSL2
- Another laptop on the same local Wi-Fi / LAN
- A cloud GPU server (e.g., RunPod, Lambda, Vast.ai, Hetzner)

## Quick Start

### 1. Run via Docker Compose
```bash
# Set your Cloud API host URL and pairing code
export CLOUD_API_URL="http://192.168.1.100:8000"
export PAIRING_CODE="PAIR-ABCDEF"

docker compose up --build -d
docker compose logs -f
```

### 2. Plug Custom Tools
Edit `backends.toml` in this folder. The command line is fixed here; a job can only supply `input_ref` and the declared parameters:
```toml
[backends.command.my_renderer]
capabilities = ["render.custom"]
argv = ["my_render_cli", "--input", "{input}", "--output", "{output}"]
outputs = ["{param.clip_id}.mp4"]
```

Pairing happens on the first start. After that the device token is in the `ytc-edge-data` volume, and `PAIRING_CODE` is no longer needed.
