# Proxy de salida (SOCKS/HTTP) para el CLOB

Si **ni tu VPS** (EE. UU., Holanda, etc.) **ni WARP** te dan un país aceptado en la [lista de geoblock](https://docs.polymarket.com/developers/CLOB/geoblock), puedes probar un **proxy o VPN comercial** que exponga **SOCKS5 o HTTP** con salida en un país que Polymarket siga permitiendo **hoy** (la lista cambia).

> **Aviso:** Cumple los ToS de Polymarket y la ley. Esta guía es solo técnica.

## 1. Requisitos

- URL de proxy que **funcione desde tu servidor** (mismo `curl` / `httpx`).
- Comprobar **país real de salida** antes de confiar:
  ```bash
  curl -x 'socks5://USER:PASS@HOST:PORT' -fsS https://ipinfo.io/json
  ```
  (Sustituye por tu URL; si el proveedor da solo hostname + puerto + credenciales, arma `socks5://user:pass@host:port`.)

## 2. Python (`httpx` / `py_clob_client`)

Instala soporte SOCKS en el venv del bot:

```bash
cd /root/polymarket_bot && ./venv/bin/pip install 'httpx[socks]'
```

## 3. `.env`

Añade (ejemplo; **no** commitees credenciales):

```env
HTTPS_PROXY=socks5://usuario:contraseña@proxy.ejemplo.com:1080
ALL_PROXY=socks5://usuario:contraseña@proxy.ejemplo.com:1080
```

Para proxy **HTTP** con auth, suele ser:

```env
HTTPS_PROXY=http://usuario:contraseña@proxy.ejemplo.com:8080
```

`run_scanner.sh` hace `source .env` **antes** de arrancar Python, y `httpx` usa estas variables (`trust_env=True`).

## 4. Verificación rápida

```bash
bash /root/polymarket_bot/scripts/verify_proxy_egress.sh
```

Debe mostrar `country` distinto de uno **bloqueado** según la doc. Luego reinicia el scanner y observa si `POST /order` deja de devolver `403` geoblock.

## 5. Por qué WARP a veces “no sirve”

WARP **no eliges país** en el plan consumer; la salida puede seguir siendo **EE. UU.** u otro bloqueado. Un proveedor con **egreso explícito** en un país permitido es más predecible **si** ese país sigue permitido en Polymarket.

## Referencias

- `docs/WARP_POLYMARKET.md` — SOCKS local vía Cloudflare WARP (misma idea de `HTTPS_PROXY`).
- `LIVE_RUNBOOK.md` — geoblock y alertas.
