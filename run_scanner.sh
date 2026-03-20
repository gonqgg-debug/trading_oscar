#!/bin/bash
LOCKFILE=/tmp/scanner.lock
if [ -f "$LOCKFILE" ]; then
  echo "Scanner already running, skipping"
  exit 0
fi
touch $LOCKFILE
cd /root/polymarket_bot
source venv/bin/activate
set -a && source .env && set +a
python3 skills/market_scanner/market_scanner.py
rm $LOCKFILE
