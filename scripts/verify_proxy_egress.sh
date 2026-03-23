#!/usr/bin/env bash
# Show egress IP/country with and without HTTPS_PROXY from .env (Polymarket geoblock sanity check).
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/.env}"

echo "=== Direct (no proxy) ==="
curl -fsS --max-time 15 https://ipinfo.io/json | sed 's/,"/,\n  "/g' | head -20 || true

# Do not `source` the whole .env (may contain bash-unfriendly values); read proxy vars only.
if [[ -f "$ENV_FILE" ]]; then
  _line="$(grep -E '^[[:space:]]*HTTPS_PROXY=' "$ENV_FILE" | tail -1 || true)"
  if [[ -n "$_line" ]]; then
    HTTPS_PROXY="${_line#*=}"
    HTTPS_PROXY="${HTTPS_PROXY#\"}"
    HTTPS_PROXY="${HTTPS_PROXY%\"}"
    HTTPS_PROXY="${HTTPS_PROXY#\'}"
    HTTPS_PROXY="${HTTPS_PROXY%\'}"
    export HTTPS_PROXY
  fi
  _line2="$(grep -E '^[[:space:]]*ALL_PROXY=' "$ENV_FILE" | tail -1 || true)"
  if [[ -n "$_line2" ]]; then
    ALL_PROXY="${_line2#*=}"
    ALL_PROXY="${ALL_PROXY#\"}"
    ALL_PROXY="${ALL_PROXY%\"}"
    ALL_PROXY="${ALL_PROXY#\'}"
    ALL_PROXY="${ALL_PROXY%\'}"
    export ALL_PROXY
  fi
fi

if [[ -z "${HTTPS_PROXY:-}" && -z "${ALL_PROXY:-}" ]]; then
  echo ""
  echo "HTTPS_PROXY / ALL_PROXY not set in $ENV_FILE — CLOB uses direct egress."
  exit 0
fi

PX="${HTTPS_PROXY:-${ALL_PROXY:-}}"
echo ""
echo "=== Via HTTPS_PROXY (httpx / py_clob_client usará esto) ==="
echo "HTTPS_PROXY is set (${#PX} chars, credentials hidden)"
curl -fsS --max-time 25 -x "$PX" https://ipinfo.io/json | sed 's/,"/,\n  "/g' | head -20 || {
  echo "curl failed — revisa URL, auth, firewall del proveedor y que sea SOCKS5/HTTP compatible con curl -x"
  exit 1
}
