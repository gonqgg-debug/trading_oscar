# Full server parity (no “half” stack)

One **coherent** production layout: **Docker OpenClaw** + **PM2** (API + scanner + optimizer) + **cron only for `market_cache`**.  
Do **not** mix this with host `run_scanner.sh` cron or with `docker compose` **scheduler** — that would run the scanner **twice**.

**Same steps on any region:** US, India, NL, etc. Region-specific entry points:

- **US droplet (stay on DigitalOcean US):** **`docs/MIGRATE_DIGITALOCEAN_US_FULL_PARITY.md`** — points here; notes **CLOB geoblock** for live orders from `US`.
- **India droplet:** **`docs/MIGRATE_DIGITALOCEAN_INDIA.md`** + this file for the full stack.

## 0) Prove what the old VPS was doing (once)

On the **old** box, save output:

```bash
crontab -l
command -v pm2 >/dev/null && pm2 list
docker ps -a
ss -tlnp | grep -E ':5000|:18789' || true
command -v openclaw; type openclaw 2>/dev/null || true
```

If the old server used **only cron** and no PM2/Docker, replicate **that** instead of this doc (this doc is the **full** stack defined in-repo).

## 1) Stop the old server (avoid double trading / DB drift)

```bash
# Old VPS
crontab -e   # remove run_scanner + market_cache lines
pm2 stop all 2>/dev/null || true
cd /root/polymarket_bot && bash scripts/compose_openclaw.sh down 2>/dev/null || true
```

## 2) New server packages

Ubuntu example:

```bash
apt update
apt install -y ca-certificates curl git python3 python3-venv python3-pip
# Docker + Compose v2 (package name varies: docker-compose-plugin or docker-compose-v2)
apt install -y docker.io docker-compose-plugin || apt install -y docker.io docker-compose-v2
systemctl enable --now docker
# PM2 (needs Node)
apt install -y nodejs npm
npm install -g pm2
```

## 3) Repo + venv (same paths as always)

```bash
cd /root/polymarket_bot
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
mkdir -p logs data
chmod +x run_scanner.sh
```

Ensure `.env` matches the old VPS (especially `MEMORY_DB_PATH=/root/polymarket_bot/data/openclaw_memory.db`).

## 4) Docker: OpenClaw only

**Always** use the wrapper so Compose does not use the project `.env` for **YAML interpolation** (values like `$btc` in `BTC_ONLY_KEYWORDS` get mangled otherwise). Services still load **`env_file: .env`**.

```bash
cd /root/polymarket_bot
bash scripts/compose_openclaw.sh pull openclaw
bash scripts/compose_openclaw.sh up -d openclaw
```

- Image in-repo: **`ghcr.io/openclaw/openclaw:latest`** (Docker Hub `openclaw/openclaw` is often **denied**).
- **Do not** start the **`scheduler`** service while PM2 runs **`oscar-scanner`** (or cron `run_scanner`).
- Legacy scheduler: `docker compose --profile legacy-scheduler up` — only if you are **not** running the scanner on the host.

OpenClaw uses **`./data` on the host** (bind mount) so the **same** `openclaw_memory.db` as PM2/cron scanner on metal.

## 5) `openclaw` CLI on the host (for `market_scanner.py` events)

The scanner runs `openclaw system event ...` via subprocess. Easiest: wrapper that **`docker exec`** into the container (adjust if the image uses another binary path):

```bash
docker exec openclaw which openclaw || docker exec openclaw sh -c 'command -v openclaw || ls -la /usr/local/bin'
```

If `openclaw` exists in the container:

```bash
cat <<'EOF' | tee /usr/local/bin/openclaw >/dev/null
#!/bin/bash
exec docker exec openclaw openclaw "$@"
EOF
chmod +x /usr/local/bin/openclaw
```

Verify:

```bash
openclaw --help 2>&1 | head -5
```

## 6) PM2: API + scanner + optimizer

```bash
cd /root/polymarket_bot
pm2 start ecosystem.config.js
pm2 save
pm2 startup systemd -u root --hp /root   # follow the command it prints if needed
```

This starts:

- **`oscar-api`** → `api.py` on **:5000**
- **`oscar-scanner`** → long-running `market_scanner.py` (**internal** `while True` loop; interval **`SCAN_INTERVAL_SEC`** in `.env`, default **300**). **No** PM2 `cron_restart` — that would fight the loop.
- **`oscar-optimizer`** → PM2 `cron_restart` **daily**; process exits after its batch (stopped until next cron is normal)

`ecosystem.config.js` **merges the repo `.env`** into each app (same idea as `run_scanner.sh` sourcing `.env`).

## 7) Cron: **only** market cache refresh

```cron
0 * * * * cd /root/polymarket_bot && ./venv/bin/python skills/market_scanner/market_cache.py --refresh >> /root/polymarket_bot/logs/cache.log 2>&1
```

**Remove** any `run_scanner.sh` line from crontab when using **`oscar-scanner`** in PM2.

## 8) Firewall (if ufw)

```bash
ufw allow OpenSSH
ufw allow 5000/tcp
ufw allow 18789/tcp   # only if you need OpenClaw gateway from outside (often you don’t)
ufw enable
```

## 9) Verification

```bash
ss -tlnp | grep -E ':5000|:18789'
docker ps --filter name=openclaw
pm2 list
crontab -l
curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5000/ || true
```

Optional: `bash scripts/verify_server_setup.sh` — section 5 expects **either** cron `run_scanner` **or** PM2 `oscar-scanner`, not both.

## 10) Mental model

| Component        | Role |
|-----------------|------|
| Docker `openclaw` | Telegram/orchestrator runtime + gateway **:18789**; shared `./data` DB |
| Host `openclaw`   | Wrapper → `docker exec` so scans can fire **system events** |
| PM2 `oscar-api`   | Flask dashboard/API **:5000** |
| PM2 `oscar-scanner` | Long-running scan loop (`SCAN_INTERVAL_SEC`, default 300s) |
| PM2 `oscar-optimizer` | Autoresearch schedule |
| Cron `market_cache` | Hourly cache refresh only |

This is **full parity** for everything the repo wires together **without** duplicate scanners.
