# Live trading runbook

This bot can place real USDC orders on Polymarket when `PAPER_TRADING=false`. Use this runbook for operations and incidents.

## Optional: Cloudflare WARP (proxy mode) for CLOB

If the VPS is in a **blocked** region (e.g. US) but you want to try routing **only** Polymarket API traffic through a local SOCKS proxy, see **`docs/WARP_POLYMARKET.md`** and **`scripts/setup_cloudflare_warp.sh`**. You still need **`httpx[socks]`** in the venv and **`HTTPS_PROXY=socks5://127.0.0.1:PORT`** in `.env`. WARP egress country is not guaranteed—verify with `curl --socks5-hostname …`.

## Region / 403 “Trading restricted”

Polymarket may return **403** with *Trading restricted in your region* on **`post_order`** (and sometimes other write paths). Enforcement is typically by **the public IP of the host calling the CLOB** (e.g. your VPS in the US or another blocked jurisdiction), **not** by your personal residence. Reading balance/preflight can still succeed while **placing orders** is blocked.

**Mitigation:** Run the bot from hosting in a **non-restricted** region per [Polymarket’s current terms / geographic policy](https://docs.polymarket.com), or trade manually from an allowed network. This is a compliance restriction; the bot cannot override it.

**DigitalOcean — change region:** Netherlands → **`docs/MIGRATE_DIGITALOCEAN_US_TO_NL.md`**; India (e.g. Bangalore) → **`docs/MIGRATE_DIGITALOCEAN_INDIA.md`**. **Always verify** [Polymarket geoblock](https://docs.polymarket.com/developers/CLOB/geoblock) for that country before paying. **VPN/SOCKS without moving VPS:** **`docs/PROXY_EGRESS_POLYMARKET.md`**, **`scripts/verify_proxy_egress.sh`**.

## Before going live

1. Set `POLY_SIGNATURE_TYPE` and `POLY_FUNDER_ADDRESS` to match your Polymarket account type (see `.env.example`). **`POLY_FUNDER_ADDRESS` must be your Polygon wallet / proxy (42-character `0x…` address), not a market outcome `token_id` (66-character `0x…`).** Mixing them up causes `Unknown format … attempted to normalize` when placing orders.
2. Set `PAPER_TRADING=false` and restart the scanner process.
3. Run Telegram `/preflight` — confirms API signing and collateral balance.
4. Run `/golive` — checklist plus live-specific checks when not in paper mode.
5. Staging: use small `MAX_SINGLE_POSITION_USD` (e.g. 5) and observe for 48 hours.

## Pause trading

- **Env:** `TRADING_PAUSED=true` in `.env`, restart.
- **Telegram:** `/pause` (timed) or `/stop` (manual_stop in runtime config).
- **Drawdown file:** presence of `DRAWDOWN_PAUSE_FILE` (default `/tmp/oscar_drawdown_pause`) blocks new trades; delete the file to resume after fixing the cause.

## Cancel open orders

- Telegram `/stop` calls CLOB `cancel_all` when `PAPER_TRADING=false`, then sets manual stop.
- You can also cancel from the Polymarket UI.

## Close a position manually

1. Open the market on polymarket.com and sell the outcome token, **or**
2. Use the CLOB API / UI for the same wallet that `POLY_PRIVATE_KEY` controls.

The bot records live trades in SQLite (`MEMORY_DB_PATH`) with `paper=0`. If you close manually, either delete or update the row, or expect reconciliation warnings in `status.json` under `reconcile_warnings`.

## Check bot vs on-chain

- Each scan logs conditional token balance mismatches vs DB into `reconcile_warnings` in the scan summary / `status.json` when divergence is large.
- Collateral balance is read via `get_balance_allowance` (USDC).

## Roll back to paper

1. Set `PAPER_TRADING=true`.
2. Restart scanner and API/dashboard if they cache env.
3. Live rows remain in the DB (`paper=0`); paper bankroll logic ignores them for sizing.

## Emergency

1. `/stop` (cancels resting orders in live mode).
2. Pause cron/PM2 for `market_scanner.py`.
3. Rotate `POLY_PRIVATE_KEY` / revoke API keys if the host is compromised.

## Daily loss cap

If `MAX_DAILY_LOSS_USD` is set positive and realized PnL for the UTC calendar day falls below that loss, new trades are blocked (`max_daily_loss_usd` in halt reasons). A Telegram alert is sent once per UTC day.
