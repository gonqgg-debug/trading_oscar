#!/usr/bin/env bash
# Run ON the bot server (e.g. India droplet): bash scripts/verify_server_setup.sh
# Exits 0 if basic checks pass; prints what to fix.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
ERR=0

echo "========== 1) Host / egress =========="
echo "hostname: $(hostname)"
echo -n "ipinfo country: "
curl -fsS --max-time 10 https://ipinfo.io/country || { echo "(curl failed)"; ERR=1; }
echo ""

echo "========== 2) Repo files =========="
for f in .env requirements.txt run_scanner.sh skills/market_scanner/market_scanner.py data/openclaw_memory.db; do
  if [[ -f "$f" ]]; then
    echo "OK  $f"
  else
    echo "MISSING  $f"
    ERR=1
  fi
done
[[ -x run_scanner.sh ]] && echo "OK  run_scanner.sh executable" || { echo "WARN  chmod +x run_scanner.sh"; ERR=1; }
echo ""

echo "========== 3) venv + deps =========="
if [[ ! -x venv/bin/python ]]; then
  echo "MISSING  venv — run: python3 -m venv venv && ./venv/bin/pip install -r requirements.txt"
  ERR=1
else
  echo "OK  venv/bin/python"
  ./venv/bin/python -c "import httpx; import py_clob_client" 2>/dev/null && echo "OK  import httpx, py_clob_client" || {
    echo "FAIL  pip install -r requirements.txt"
    ERR=1
  }
  ./venv/bin/python -c "import socksio" 2>/dev/null && echo "OK  socksio (for HTTPS_PROXY if used)" || echo "WARN  no socksio — only needed if HTTPS_PROXY=socks5://..."
fi
echo ""

echo "========== 4) .env proxy (optional) =========="
if grep -qE '^[[:space:]]*HTTPS_PROXY=|^ALL_PROXY=' .env 2>/dev/null; then
  echo "NOTE  HTTPS_PROXY/ALL_PROXY set — CLOB uses proxy; ensure it is reachable from this host."
else
  echo "OK  no HTTPS_PROXY (direct egress)"
fi
echo ""

echo "========== 5) Scanner (cron XOR PM2) =========="
CRON_RS=0
PM2_SC=0
if command -v crontab >/dev/null; then
  crontab -l 2>/dev/null | grep -q run_scanner && CRON_RS=1 || true
fi
if command -v pm2 >/dev/null 2>&1; then
  pm2 describe oscar-scanner >/dev/null 2>&1 && PM2_SC=1 || true
fi
if [[ "$CRON_RS" -eq 1 && "$PM2_SC" -eq 1 ]]; then
  echo "FAIL  both crontab run_scanner and PM2 oscar-scanner — use only one"
  ERR=1
elif [[ "$CRON_RS" -eq 1 ]]; then
  echo "OK  scanner via cron:"
  crontab -l 2>/dev/null | grep run_scanner || true
elif [[ "$PM2_SC" -eq 1 ]]; then
  echo "OK  scanner via PM2 (oscar-scanner)"
else
  echo "FAIL  neither cron run_scanner nor PM2 oscar-scanner"
  ERR=1
fi
echo ""

echo "========== 6) PM2 (if used) =========="
if command -v pm2 >/dev/null 2>&1; then
  pm2 list 2>/dev/null || true
else
  echo "SKIP  pm2 not installed"
fi
echo ""

echo "========== 7) Quick import (same as run_scanner cwd) =========="
if [[ -x venv/bin/python ]]; then
  (cd "$ROOT/skills/market_scanner" && "$ROOT/venv/bin/python" -c "import memory" 2>/dev/null) && echo "OK  memory import from skills/market_scanner/" || \
    echo "WARN  memory import failed — check venv and repo layout"
fi

echo ""
if [[ "$ERR" -eq 0 ]]; then
  echo "========== Summary: basic checks OK =========="
  echo "Next: live test — source .env && ./venv/bin/python skills/market_scanner/market_scanner.py (Ctrl+C after one scan), or wait for cron / PM2 oscar-scanner."
else
  echo "========== Summary: fix items above (ERR=$ERR) =========="
  exit 1
fi
