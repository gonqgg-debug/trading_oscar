# Migrar Oscar a DigitalOcean — India (BLR / región india)

Objetivo: que el **egress IP** del servidor sea **indio** (u otra región DO en India), en lugar de EE. UU. u otra zona bloqueada por el CLOB de Polymarket.

## 0. OBLIGATORIO antes de pagar el droplet

1. Abre la [lista oficial de geoblock](https://docs.polymarket.com/developers/CLOB/geoblock) y busca **India (`IN`)**: *Blocked*, *Close-only* o permitido. **La lista cambia** — no asumas que India está OK hasta leerla.
2. Tras crear el droplet (o en una prueba), confirma el país del IP:
   ```bash
   curl -fsS https://ipinfo.io/country
   ```
   Debe ser **`IN`** (o el código que esperes).

Si India está bloqueada o solo *close-only*, este traslado **no** quitará el `403` en `POST /order`; tendrías que elegir **otro país** en DO o un **proxy** (`docs/PROXY_EGRESS_POLYMARKET.md`).

## 1. Crear droplet en India (DigitalOcean)

1. **Create** → **Droplets**.
2. **Region:** elige **India** en el selector (suele aparecer **Bangalore** / **Bengaluru**). El slug del datacenter en la API suele ser **`blr1`**; en la UI basta con elegir la región India que ofrezcan.
3. Imagen: Ubuntu 24.04 LTS (o la misma que uses ahora).
4. Plan: al menos equivalente al droplet actual.
5. **SSH keys** habituales.
6. (Opcional) **Reserved IP** si quieres IP fija para DNS.

> Si más adelante DO añade otra ciudad en India (p. ej. Mumbai), el flujo es el mismo: región India + verificar `ipinfo.io/country`.

## 2. Parar el bot en el servidor viejo

Igual que en cualquier migración:

```bash
crontab -e   # comenta la línea de run_scanner.sh
pm2 stop all && pm2 save   # si usas PM2
```

## 3. Copiar proyecto y datos

```bash
rsync -avz --exclude 'venv' --exclude '__pycache__' --exclude '.git' \
  /root/polymarket_bot/ root@NEW_IP_INDIA:/root/polymarket_bot/
```

Copia **`.env`** por un canal seguro si no va en el rsync. Incluye **`data/openclaw_memory.db`** y demás `data/*` que uses.

## 4. Instalar en el droplet nuevo (India)

```bash
ssh root@NEW_IP_INDIA
cd /root/polymarket_bot
apt update && apt install -y python3 python3-venv python3-pip
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
mkdir -p logs data
```

Revisa `.env`: rutas bajo `/root/polymarket_bot`, mismas API keys.

**Quita** `HTTPS_PROXY` / `ALL_PROXY` si solo los usabas para sortear EE. UU. desde el VPS viejo; en India el tráfico debería salir directo por el nuevo IP.

## 5. Cron

```cron
*/5 * * * * /root/polymarket_bot/run_scanner.sh >> /root/polymarket_bot/logs/cron.log 2>&1
```

## 6. PM2 (dashboard / API)

**Paridad completa (OpenClaw Docker + PM2 + cron solo cache):** sigue **`docs/FULL_SERVER_PARITY.md`** — evita medias tintas y el scanner duplicado.

Resumen mínimo solo API:

```bash
cd /root/polymarket_bot
pm2 start ecosystem.config.js   # o tu proceso `dashboard-api`
pm2 save
```

## 7. Firewall y DNS

- `ufw allow OpenSSH` y el puerto del dashboard (p. ej. `5000/tcp`).
- Actualiza el **A record** (o Reserved IP) al nuevo droplet en India.

## 8. Checklist automático (en el droplet)

Con el repo actualizado:

```bash
cd /root/polymarket_bot && bash scripts/verify_server_setup.sh
```

## 9. Pruebas

1. `curl -fsS https://ipinfo.io/json` → `country` = `IN` (típico).
2. `PAPER_TRADING=true` un ciclo de scanner (opcional).
3. Live: `/preflight` por Telegram y un scan; comprobar que **no** hay `403` geoblock en órdenes.

## 10. Apagar el droplet viejo

Cuando todo esté estable, destruye o apaga el servidor anterior para no pagar dos.

## Paridad India ↔ EE. UU.

Misma rama/repo en ambos droplets: **`git pull`** (o `rsync` del repo) y mismos pasos en **`docs/FULL_SERVER_PARITY.md`**. Detalles que deben coincidir: imagen **GHCR** OpenClaw, **`scripts/compose_openclaw.sh`** para Compose, PM2 **`oscar-scanner`** sin `cron_restart`, crontab **solo** `market_cache`, y **`verify_server_setup.sh`** (cron XOR PM2).

## Otras guías

- **EE. UU. (stack completo sin mudar de región):** `docs/MIGRATE_DIGITALOCEAN_US_FULL_PARITY.md` + `docs/FULL_SERVER_PARITY.md`
- **Holanda (AMS):** `docs/MIGRATE_DIGITALOCEAN_US_TO_NL.md` (misma idea; verifica si NL sigue permitida).
- **Proxy sin mudar VPS:** `docs/PROXY_EGRESS_POLYMARKET.md`
- Operación live: `LIVE_RUNBOOK.md`
