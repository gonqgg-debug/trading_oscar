#!/bin/bash
# Advisory lock: released automatically when this shell exits (crash-safe; no stale touch/rm).
exec 9>/tmp/scanner.lock
if ! flock -n 9; then
  echo "$(date -Is) Scanner already running, skipping"
  exit 0
fi
cd /root/polymarket_bot
source venv/bin/activate
set -a && source .env && set +a
python3 skills/market_scanner/market_scanner.py
