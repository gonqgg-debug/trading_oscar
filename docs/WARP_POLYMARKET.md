# Cloudflare WARP (modo proxy) para el CLOB de Polymarket

Si tu VPS está en una región **bloqueada** (p. ej. EE. UU.), Polymarket devuelve `403` en `POST /order`. Una opción técnica es enviar **solo** el tráfico del cliente CLOB por un proxy SOCKS local que expone **WARP en modo proxy**.

> **Aviso:** Revisa los términos de Polymarket y la ley aplicable. Esta guía es solo configuración técnica.

## 1. Instalar WARP

```bash
sudo bash /root/polymarket_bot/scripts/setup_cloudflare_warp.sh
```

## 2. Registrar y conectar (modo proxy)

```bash
sudo warp-cli registration new
# o: sudo warp-cli register

sudo warp-cli --accept-tos mode proxy
sudo warp-cli --accept-tos proxy port 40000
sudo warp-cli --accept-tos connect
```

Comprueba que el servicio está activo:

```bash
systemctl status warp-svc --no-pager
```

## 3. Comprobar IP de salida por el SOCKS

```bash
curl --socks5-hostname 127.0.0.1:40000 -fsS https://ifconfig.me
curl --socks5-hostname 127.0.0.1:40000 -fsS https://ipinfo.io/country
```

Si sigue saliendo `US` u otro país bloqueado, WARP **no** resolverá el geoblock; necesitarías otro egress (otro VPS en región permitida, etc.).

## 4. Dependencia Python (SOCKS para httpx)

`py_clob_client` usa `httpx`. Para `socks5://` hace falta el extra:

```bash
cd /root/polymarket_bot
./venv/bin/pip install -r requirements.txt
# o explícito: ./venv/bin/pip install 'httpx[socks]'
```

## 5. Variables de entorno (`.env`)

Añade (mismo puerto que `set-proxy-port`):

```env
HTTPS_PROXY=socks5://127.0.0.1:40000
ALL_PROXY=socks5://127.0.0.1:40000
```

`run_scanner.sh` hace `source .env` **antes** de lanzar Python, así `httpx` (con `trust_env=True`) usará el proxy para las peticiones al CLOB.

## 6. Modo WARP completo (no recomendado salvo prueba)

Si usas `warp-cli set-mode warp` y `warp-cli connect`, **todo** el tráfico del servidor sale por WARP. Suele ser más intrusivo que el modo proxy + `.env`.

## 7. Cron / reinicios

- Asegúrate de que `warp-svc` arranque con el sistema: `systemctl enable warp-svc`.
- Si el scanner arranca **antes** que WARP, las órdenes fallarán hasta que el SOCKS escuche en `127.0.0.1:40000`.

## 8. Si WARP no cambia el país de salida

WARP consumer **no elige país**; la salida puede seguir siendo bloqueada. Para un **SOCKS/HTTP con egress conocido** (VPN comercial, etc.), usa **`docs/PROXY_EGRESS_POLYMARKET.md`** y `scripts/verify_proxy_egress.sh`.

## Referencias

- [Polymarket CLOB geoblock](https://docs.polymarket.com/developers/CLOB/geoblock)
- [Cloudflare WARP for Linux / proxy mode](https://blog.cloudflare.com/announcing-warp-for-linux-and-proxy-mode/)
- `docs/PROXY_EGRESS_POLYMARKET.md` — proxy ajeno a WARP
