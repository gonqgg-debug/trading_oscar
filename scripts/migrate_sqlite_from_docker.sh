#!/usr/bin/env bash
# Copy SQLite from Docker named volume to local path (adjust volume name).
set -euo pipefail
VOL="${1:-openclaw_data}"
DEST="${2:-/root/polymarket_bot/data/openclaw_memory.db}"
mkdir -p "$(dirname "$DEST")"
cid=$(docker run -d -v "$VOL":/from alpine true 2>/dev/null || true)
if [[ -z "${cid:-}" ]]; then
  echo "Could not mount volume $VOL — set MEMORY_DB_PATH manually."
  exit 1
fi
docker cp "$cid:/data/openclaw_memory.db" "$DEST" 2>/dev/null || docker cp "$cid:/from/openclaw_memory.db" "$DEST"
docker rm -f "$cid" >/dev/null
echo "Copied to $DEST"
