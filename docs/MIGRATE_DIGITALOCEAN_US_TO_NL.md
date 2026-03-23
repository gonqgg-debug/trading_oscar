# Migrar Oscar de DigitalOcean (EE. UU.) a Holanda (AMS)

**Importante (2025–2026):** Polymarket ha ampliado restricciones; **Holanda y muchos otros países** pueden figurar como *Blocked* o *Close-only* en la [lista oficial](https://docs.polymarket.com/developers/CLOB/geoblock). **No asumas** que un droplet en `ams3` desbloquea el CLOB: comprueba la tabla **antes** de pagar por el servidor. Alternativa técnica: **proxy de salida** en país permitido → `docs/PROXY_EGRESS_POLYMARKET.md`.

**Si tu plan es India (Bangalore / región india en DO):** usa **`docs/MIGRATE_DIGITALOCEAN_INDIA.md`** y verifica en la misma lista si **India (`IN`)** está permitida.

Objetivo (si NL u otra región sigue permitida para tu caso): que el **egress IP** del servidor no sea de una región **bloqueada** (p. ej. EE. UU.). En DigitalOcean, crea el droplet en **`Amsterdam 3 (ams3)`** solo tras validar la doc anterior.

## 0. Antes de tocar nada

- **Confirma** en la doc de Polymarket que **NL** (u otra región DO que elijas) no está *Blocked* / es aceptable para tu caso.
- En el droplet **nuevo**, comprueba el país del IP **antes** de dar por buena la migración:
  ```bash
  curl -fsS https://ipinfo.io/country
  ```

## 1. Crear droplet en Holanda

1. DigitalOcean → **Create** → **Droplets**.
2. **Region:** `Amsterdam` → datacenter **`ams3`** (o el que prefieras en NL).
3. Imagen: misma familia que ahora (p. ej. Ubuntu 24.04 LTS).
4. Tamaño: al menos el que ya usas; el bot no exige mucho CPU salvo que tengas mucho tráfico al dashboard.
5. **SSH keys** del mismo equipo que usas para administrar.
6. (Opcional) **Reserved IP** / Floating IP si quieres cambiar DNS sin re-apuntar al IP efímero.

## 2. Parar el bot en el servidor viejo (EE. UU.)

Evita **dos procesos** escribiendo en la misma DB o colocando órdenes a la vez.

```bash
# Cron: comenta o borra la línea del scanner
crontab -e

# PM2 (si tienes dashboard-api u otros)
pm2 stop all
pm2 save
```

## 3. Copiar el proyecto al droplet nuevo

Desde el **servidor viejo** (o desde tu laptop con acceso a ambos), ejemplo con `rsync`:

```bash
# Ajusta NEW_IP y usuario (suele ser root)
rsync -avz --exclude 'venv' --exclude '__pycache__' --exclude '.git' \
  /root/polymarket_bot/ root@NEW_IP:/root/polymarket_bot/
```

O: `git clone` en el nuevo servidor y luego copia **solo** lo que no está en git:

- `.env` (por un canal seguro: `scp`, 1Password, etc.)
- `data/openclaw_memory.db`
- `data/market_cache.json`, `data/runtime_config.json` si los usas
- `status.json` si quieres conservar el último estado del dashboard
- `logs/` (opcional)

**No subas `.env` al repositorio.**

## 4. Instalar en el droplet nuevo (Holanda)

```bash
ssh root@NEW_IP
cd /root/polymarket_bot
apt update && apt install -y python3 python3-venv python3-pip
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
mkdir -p logs data
```

Comprueba que `.env` tiene al menos:

- `MEMORY_DB_PATH=/root/polymarket_bot/data/openclaw_memory.db`
- `MARKET_CACHE_PATH=...` si lo usabas
- Mismas claves Polymarket / Telegram / Anthropic que en el servidor viejo

Si usabas **WARP + `HTTPS_PROXY`** solo para saltar el geoblock de EE. UU., en NL normalmente **puedes quitar** `HTTPS_PROXY` y `ALL_PROXY` del `.env` y no depender del SOCKS.

## 5–6. Stack completo en el droplet **nuevo** (recomendado)

Para **la misma configuración completa** (Docker OpenClaw + PM2 con scanner + API + optimizer + cron solo `market_cache`), no mezcles “solo cron” con PM2 scanner:

**→ [`docs/FULL_SERVER_PARITY.md`](FULL_SERVER_PARITY.md)** (secciones 2–9 en el servidor **nuevo**).

**→** En el servidor que **sigue en EE. UU.**, el equivalente es [`docs/MIGRATE_DIGITALOCEAN_US_FULL_PARITY.md`](MIGRATE_DIGITALOCEAN_US_FULL_PARITY.md).

---

### Alternativa mínima (solo cron + PM2 API) — no es paridad total

Si **no** quieres el stack completo y prefieres lo mínimo:

**Cron del scanner**

```bash
crontab -e
```

```cron
*/5 * * * * /root/polymarket_bot/run_scanner.sh >> /root/polymarket_bot/logs/cron.log 2>&1
```

`run_scanner.sh` asume el repo en **`/root/polymarket_bot`**.

**Dashboard / API (PM2)** — si el scanner va **solo** por cron, arranca **solo** la API (no todo `ecosystem.config.js`):

```bash
npm i -g pm2
cd /root/polymarket_bot
pm2 start ecosystem.config.js --only oscar-api
pm2 save
```

En `ecosystem.config.js` los paths están en `/root/polymarket_bot`; edita `cwd` si tu ruta difiere.

## 7. Firewall

- Abre solo lo necesario (p. ej. **22** para SSH, **5000** u otro si expones Flask).
- `ufw allow OpenSSH` y `ufw allow 5000/tcp` (ejemplo), luego `ufw enable`.

## 8. DNS (si accedes por dominio o IP fija)

- Apunta el **A record** al IP del droplet de **Amsterdam**, o asigna una **Reserved IP** en DO y apunta a esa.

## 9. Pruebas en el servidor nuevo

1. `curl -fsS https://ipinfo.io/country` → no debe ser `US` si el objetivo es salir del bloqueo US.
2. Un scan en **paper** si quieres calentar:
   ```bash
   cd /root/polymarket_bot && PAPER_TRADING=true ./venv/bin/python skills/market_scanner/market_scanner.py
   ```
   (Ctrl+C tras un ciclo si está en loop; o usa el cron y revisa `logs/cron.log`.)
3. **Live:** `PAPER_TRADING=false`, Telegram `/preflight`, luego deja un scan; `POST /order` no debe devolver 403 por geoblock si el IP está permitido.

## 10. Apagar o limpiar el droplet viejo

Cuando el nuevo lleve un día estable:

- Destruye o **apaga** el droplet de EE. UU. para no pagar dos.
- Si rotaste secretos al mudarte, revoca claves viejas en Polymarket / Telegram si aplica.

## Referencias en este repo

- `docs/FULL_SERVER_PARITY.md` — stack completo (Docker OpenClaw + PM2 + cron cache).
- `docs/MIGRATE_DIGITALOCEAN_US_FULL_PARITY.md` — mismo stack en droplet **US**.
- `run_scanner.sh` — lock `/tmp/scanner.lock`, `source .env`, scanner.
- `ecosystem.config.js` — `oscar-api`, paths bajo `/root/polymarket_bot`.
- `LIVE_RUNBOOK.md` — operación live y geoblock.
- `docs/WARP_POLYMARKET.md` — solo si sigues usando proxy SOCKS.
