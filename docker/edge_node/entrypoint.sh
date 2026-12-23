#!/bin/sh
# Pair on first start (the code is single-use), then run the worker.
set -e
CONFIG="$HOME/.config/ytclipper/edge_config.json"
if [ "$1" = "run" ] && [ ! -f "$CONFIG" ]; then
    if [ -z "$PAIRING_CODE" ] || [ -z "$CLOUD_API_URL" ]; then
        echo "Not paired. Set CLOUD_API_URL and PAIRING_CODE for the first start." >&2
        exit 64
    fi
    python -m ytc_edge pair --code "$PAIRING_CODE" --api-url "$CLOUD_API_URL"
fi
unset PAIRING_CODE
exec python -m ytc_edge "$@"
