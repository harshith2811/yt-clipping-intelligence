#!/usr/bin/env bash
set -e

if [ -z "$CLOUD_API_URL" ]; then
    echo "Usage: CLOUD_API_URL=http://<host-ip>:8000 PAIRING_CODE=PAIR-XXXXXX ./start_edge.sh"
    exit 1
fi

echo "Building and launching YTC Standalone Edge Node container..."
docker compose up --build -d
echo "Edge node is running in background. View logs with: docker compose logs -f"
