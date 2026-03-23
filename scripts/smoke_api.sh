#!/usr/bin/env bash
# Tier 0–1 rollout smoke checks for the Oscar dashboard API.
# Tier 4 (Telegram reply shapes): ../venv/bin/python scripts/verify_telegram_commands.py
# Usage:
#   BASE_URL=http://127.0.0.1:5000 ./scripts/smoke_api.sh
#   CONTROL_API_TOKEN=secret BASE_URL=https://example.com ./scripts/smoke_api.sh
# Optional:
#   MEMORY_DB_PATH=/path/to.db   — Tier 0 file existence (E0.3)
#   STRICT_STATUS=1               — fail if GET /status has no last_scan (needs a prior scanner run)
#   SMOKE_SKIP_CONTROL_PATCH=1    — skip POST /control round-trip (A9)
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:5000}"
BASE_URL="${BASE_URL%/}"

die() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "OK   $*"; }

command -v curl >/dev/null || die "curl required"
command -v jq >/dev/null || die "jq required"

# --- Tier 0 ---
if [[ -n "${MEMORY_DB_PATH:-}" ]]; then
  [[ -f "$MEMORY_DB_PATH" ]] || die "E0.3 MEMORY_DB_PATH file missing: $MEMORY_DB_PATH"
  ok "E0.3 DB file exists: $MEMORY_DB_PATH"
fi

if command -v pm2 >/dev/null 2>&1 && [[ "${SMOKE_CHECK_PM2:-}" == "1" ]]; then
  pm2 list | grep -q oscar-api || die "E0.2 pm2: oscar-api not found in pm2 list"
  ok "E0.2 pm2 oscar-api present"
fi

curl_json() {
  local url="$1"
  shift
  curl -sfS "$@" "$url"
}

# --- Tier 1: public JSON endpoints ---
curl_json "$BASE_URL/stats" | jq -e '
  (.win_rate | type == "number")
  and (.total_pnl_usd | type == "number")
  and (.total_resolved_trades | type == "number")
  and (.avg_edge | type == "number")
  and (.avg_confidence | type == "number")
  and (.paper_trading | type == "boolean")
' >/dev/null || die "A1 /stats schema"
ok "A1 /stats"

curl_json "$BASE_URL/trades" | jq -e 'type == "array" and length <= 200' >/dev/null || die "A2 /trades"
ok "A2 /trades"

curl_json "$BASE_URL/positions" | jq -e 'type == "array"' >/dev/null || die "A3 /positions"
ok "A3 /positions"

curl_json "$BASE_URL/calibration" | jq -e '
  (.calibration_curve | type == "array")
  and (has("count_all"))
' >/dev/null || die "A4 /calibration"
ok "A4 /calibration"

curl_json "$BASE_URL/autoresearch" | jq -e 'type == "array"' >/dev/null || die "A5 /autoresearch"
ok "A5 /autoresearch"

curl_json "$BASE_URL/preflight" | jq -e '
  (.checks | type == "object")
  and (.checks.all_pass | type == "boolean")
' >/dev/null || die "A6 /preflight"
ok "A6 /preflight"

code_root=$(curl -sS -o /dev/null -w "%{http_code}" "$BASE_URL/")
[[ "$code_root" == "200" ]] || die "A10 GET / HTTP $code_root"
ok "A10 GET /"

status_body=$(curl_json "$BASE_URL/status")
echo "$status_body" | jq -e 'type == "object"' >/dev/null || die "A7 /status not object"
if [[ "${STRICT_STATUS:-}" == "1" ]]; then
  echo "$status_body" | jq -e '.last_scan != null' >/dev/null || die "A7 /status missing last_scan (run scanner once or unset STRICT_STATUS)"
fi
ok "A7 /status"

# --- /control: detect auth requirement ---
code_nc=$(curl -sS -o /dev/null -w "%{http_code}" "$BASE_URL/control")
auth_hdr=()
if [[ "$code_nc" == "401" ]]; then
  [[ -n "${CONTROL_API_TOKEN:-}" ]] || die "Server requires /control auth — set CONTROL_API_TOKEN"
  auth_hdr=(-H "Authorization: Bearer ${CONTROL_API_TOKEN}")
  ok "control 401 without bearer (auth required)"
elif [[ "$code_nc" == "200" ]]; then
  [[ -n "${CONTROL_API_TOKEN:-}" ]] && auth_hdr=(-H "Authorization: Bearer ${CONTROL_API_TOKEN}")
  ok "GET /control without bearer ($code_nc)"
else
  die "GET /control unexpected HTTP $code_nc"
fi

ctrl=$(curl -sfS "${auth_hdr[@]}" "$BASE_URL/control") || die "A8 GET /control failed"
if ! echo "$ctrl" | jq -e '
  (.config | type == "object")
  and (.effective_risk | type == "object")
  and (.effective_weather | type == "object")
  and (.paper_trading | type == "boolean")
  and (.env_trading_paused | type == "boolean")
' >/dev/null; then
  echo "A8 /control response keys: $(echo "$ctrl" | jq -c 'keys')" >&2
  if ! echo "$ctrl" | jq -e 'has("effective_weather")' >/dev/null; then
    echo "HINT: missing effective_weather usually means the API process is running old code — restart it (e.g. pm2 restart dashboard-api or oscar-api)." >&2
  fi
  die "A8 /control schema"
fi
ok "A8 GET /control"

# --- A9: PATCH risk.min_edge round-trip (optional) ---
if [[ -n "${CONTROL_API_TOKEN:-}" && "${SMOKE_SKIP_CONTROL_PATCH:-}" != "1" ]]; then
  orig=$(echo "$ctrl" | jq '.effective_risk.min_edge')
  if echo "$orig" | jq -e 'type == "null"' >/dev/null 2>&1; then
    probe_json="0.09"
  else
    ov=$(echo "$orig" | jq -r '.')
    if awk -v v="$ov" 'BEGIN { exit !(v + 0 == 0.08) }'; then
      probe_json="0.09"
    else
      probe_json="0.08"
    fi
  fi
  patch=$(jq -nc --argjson p "$probe_json" '{"risk":{"min_edge":$p}}')
  curl -sfS "${auth_hdr[@]}" -X POST "$BASE_URL/control" \
    -H "Content-Type: application/json" \
    -d "$patch" | jq -e '.ok == true' >/dev/null || die "A9 POST /control patch"
  after=$(curl -sfS "${auth_hdr[@]}" "$BASE_URL/control" | jq '.effective_risk.min_edge')
  echo "$after" | jq -e --argjson p "$probe_json" '. == $p' >/dev/null || die "A9 effective_risk.min_edge mismatch after patch"
  restore=$(jq -nc --argjson o "$orig" '{"risk":{"min_edge":$o}}')
  curl -sfS "${auth_hdr[@]}" -X POST "$BASE_URL/control" \
    -H "Content-Type: application/json" \
    -d "$restore" | jq -e '.ok == true' >/dev/null || die "A9 restore POST /control"
  ok "A9 POST /control round-trip min_edge"
elif [[ -z "${CONTROL_API_TOKEN:-}" ]]; then
  echo "SKIP A9 POST /control (set CONTROL_API_TOKEN to test authenticated patch)"
fi

# invalid JSON -> 400
if [[ -n "${CONTROL_API_TOKEN:-}" ]]; then
  code_bad=$(curl -sS -o /dev/null -w "%{http_code}" "${auth_hdr[@]}" -X POST "$BASE_URL/control" \
    -H "Content-Type: application/json" -d '"not-an-object"')
  [[ "$code_bad" == "400" ]] || die "POST /control invalid JSON expected 400, got $code_bad"
  ok "POST /control invalid body -> 400"
fi

echo "All executed smoke checks passed."
