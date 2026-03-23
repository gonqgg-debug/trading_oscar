# DigitalOcean EE. UU. — stack completo (paridad total)

Misma configuración “entera” que en **`docs/FULL_SERVER_PARITY.md`**, aplicada **en el droplet que sigue en Estados Unidos** (no es una migración de región; es dejar el US igual de completos que India).

## 0) Geoblock (obligatorio entenderlo)

Desde un **IP de EE. UU.**, Polymarket puede devolver **403** en **`POST /order`** (trading restringido). El stack completo **sí** sirve para **paper**, **dashboard**, **scans**, **Telegram** y **OpenClaw**; el **live** con órdenes reales puede no ser viable hasta mudar de región o usar proxy permitido.

- **`LIVE_RUNBOOK.md`** — operación y 403.
- Lista oficial: [CLOB geoblock](https://docs.polymarket.com/developers/CLOB/geoblock).

## 1) Actualizar el repo en el servidor US

```bash
ssh root@TU_IP_US   # ej. Host `polybot` en ~/.ssh/config
cd /root/polymarket_bot
git pull   # o rsync desde tu máquina / desde India si este es el origen
```

Necesitas el **`docker-compose.yml` actual** (OpenClaw con `./data:/data` y `scheduler` solo con perfil `legacy-scheduler`).

## 2) Stack completo — mismos pasos que el doc maestro

Abre y ejecuta en orden:

**→ [`docs/FULL_SERVER_PARITY.md`](FULL_SERVER_PARITY.md)**

| En el US | Qué hacer |
|----------|-----------|
| **§1 “Stop old server”** | **Omítelo** si este droplet **es** el que estás configurando (no es el “viejo”). Úsalo solo si apagas **otro** servidor que aún corre el bot. |
| **§2–§9** | Igual: paquetes (Docker, Node, PM2), venv, `docker compose up -d openclaw`, wrapper `/usr/local/bin/openclaw`, `pm2 start ecosystem.config.js`, crontab **solo** `market_cache`, firewall, verificación. |

## 3) Transición desde “solo cron” (típico en US)

Si ahora solo tienes `run_scanner.sh` en crontab:

1. Instala Docker + PM2 como en **§2** del doc maestro.
2. Levanta OpenClaw y el wrapper (**§4–§5**).
3. Arranca PM2 (**§6**).
4. `crontab -e`: **borra** la línea de `run_scanner.sh`; **deja** (o añade) la horaria de `market_cache.py --refresh` (**§7**).

Así evitas **dos** scanners (cron + `oscar-scanner`).

## 4) Checklist rápido en el US

```bash
ss -tlnp | grep -E ':5000|:18789'
docker ps --filter name=openclaw
pm2 list
crontab -l
curl -fsS https://ipinfo.io/country
```

`ipinfo` saldrá **`US`**; es esperado en este doc.

## 5) Relación con otros documentos

| Doc | Uso |
|-----|-----|
| **`FULL_SERVER_PARITY.md`** | Comandos canónicos (cualquier región). |
| **`MIGRATE_DIGITALOCEAN_INDIA.md`** | Mudanza a India; sección **Paridad India ↔ EE. UU.** — mismo repo/proceso en ambos servidores. |
| **`MIGRATE_DIGITALOCEAN_US_TO_NL.md`** | Mudanza US → Amsterdam; stack completo en el **nuevo** droplet vía **`FULL_SERVER_PARITY.md`**. |

Tras cambios en el repo (Compose GHCR, `compose_openclaw.sh`, PM2, etc.), en **US** e **India** ejecuta **`git pull`** y reaplica **`bash scripts/compose_openclaw.sh pull openclaw && bash scripts/compose_openclaw.sh up -d openclaw`**, luego **`pm2 restart all --update-env`** (o `pm2 delete` + `pm2 start ecosystem.config.js`).

## 6) SSH config (opcional)

En **tu laptop**, `~/.ssh/config`:

```sshconfig
Host polybot-us
    HostName TU_IP_US
    User root
```

Luego: `ssh polybot-us`.
