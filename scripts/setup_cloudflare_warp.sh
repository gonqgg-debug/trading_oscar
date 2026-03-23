#!/usr/bin/env bash
# Install Cloudflare WARP on Debian/Ubuntu and print steps to use Proxy Mode for Polymarket CLOB only.
# Run as root: sudo bash scripts/setup_cloudflare_warp.sh
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Run as root: sudo $0"
  exit 1
fi

CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME:-}")"
if [[ -z "$CODENAME" ]]; then
  echo "Could not detect VERSION_CODENAME from /etc/os-release"
  exit 1
fi

echo "==> Adding Cloudflare WARP apt repo ($CODENAME)"
curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg | gpg --yes --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ ${CODENAME} main" \
  > /etc/apt/sources.list.d/cloudflare-client.list

apt-get update -y
apt-get install -y cloudflare-warp

echo "==> Enabling WARP service"
systemctl enable warp-svc 2>/dev/null || true
systemctl restart warp-svc

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "Next steps (run as root or with sudo):"
echo ""
echo "  1) Register this machine (one-time, may open a link or show a code):"
echo "       warp-cli registration new"
echo "     Or legacy:"
echo "       warp-cli register"
echo ""
echo "  2) Use LOCAL SOCKS5 only (recommended: rest of VPS traffic unchanged):"
echo "       warp-cli --accept-tos mode proxy"
echo "       warp-cli --accept-tos proxy port 40000"
echo "       warp-cli --accept-tos connect"
echo ""
echo "  3) Confirm egress IP through the proxy (should NOT be US if geoblock was the issue):"
echo "       curl --socks5-hostname 127.0.0.1:40000 -fsS https://ifconfig.me"
echo "       curl --socks5-hostname 127.0.0.1:40000 -fsS https://ipinfo.io/country"
echo ""
echo "  4) In polymarket_bot venv install SOCKS support for httpx (py_clob_client):"
echo "       cd /root/polymarket_bot && ./venv/bin/pip install 'httpx[socks]'"
echo ""
echo "  5) Add to .env (same port as set-proxy-port):"
echo "       HTTPS_PROXY=socks5://127.0.0.1:40000"
echo "       ALL_PROXY=socks5://127.0.0.1:40000"
echo ""
echo "  6) Restart scanner / cron. Polymarket API calls use httpx and pick up these env vars."
echo ""
echo "Note: WARP exit country is not guaranteed; verify step 3. Using WARP to trade may conflict"
echo "with Polymarket policies — read https://docs.polymarket.com/developers/CLOB/geoblock"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
