"""
Live trading helpers: balance, preflight, order retries, fill polling, alerts.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from py_clob_client import ClobClient
from py_clob_client.clob_types import AssetType, BalanceAllowanceParams, OrderArgs, OrderType

log = logging.getLogger("live_utils")

_PAPER = os.environ.get("PAPER_TRADING", "false").lower() == "true"
LIVE_ALERTS = os.environ.get("LIVE_ALERTS", "false" if _PAPER else "true").lower() == "true"

# Polymarket CLOB returns USDC collateral in 6-decimal atomic units (same as on-chain USDC).
_COLLATERAL_DECIMALS = 6


def fetch_collateral_usd(poly: ClobClient) -> float:
    """USDC collateral balance in USD via CLOB balance-allowance."""
    try:
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=-1)
        raw = poly.get_balance_allowance(params)
        if not isinstance(raw, dict):
            return 0.0
        bal = raw.get("balance") or raw.get("available") or raw.get("total")
        if bal is None:
            return 0.0
        atomic = float(bal)
        return round(atomic / (10**_COLLATERAL_DECIMALS), 6)
    except Exception as e:
        log.warning("fetch_collateral_usd: %s", e)
        return 0.0


def fetch_conditional_balance_shares(poly: ClobClient, token_id: str) -> float | None:
    """Best-effort conditional token balance for reconciliation."""
    if not token_id:
        return None
    try:
        params = BalanceAllowanceParams(
            asset_type=AssetType.CONDITIONAL, token_id=str(token_id), signature_type=-1
        )
        raw = poly.get_balance_allowance(params)
        if not isinstance(raw, dict):
            return None
        bal = raw.get("balance") or raw.get("available")
        if bal is None:
            return None
        return float(bal)
    except Exception as e:
        log.debug("fetch_conditional_balance_shares: %s", e)
        return None


def preflight_live(poly: ClobClient) -> tuple[bool, str]:
    """
    Verify L2 auth and non-zero collateral. Returns (ok, message).
    """
    try:
        poly.set_api_creds(poly.derive_api_key())
    except Exception as e:
        return False, f"derive_api_key failed: {e}"
    # Sync on-chain allowance/balance into CLOB after user enables trading or deposits in the UI.
    try:
        poly.update_balance_allowance(
            BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=-1)
        )
    except Exception as e:
        log.debug("preflight update_balance_allowance (collateral sync): %s", e)
    usdc = fetch_collateral_usd(poly)
    if usdc <= 0:
        try:
            poly.update_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=-1)
            )
            usdc = fetch_collateral_usd(poly)
        except Exception as e:
            log.debug("update_balance_allowance (collateral refresh): %s", e)
    if usdc <= 0:
        hint = _preflight_zero_collateral_hint(poly)
        hint += (
            " If you recently set POLY_SIGNATURE_TYPE=1 but saw ~correct USDC with the default (2), "
            "your account may be on the Gnosis-safe path — set POLY_SIGNATURE_TYPE=2 with the same "
            "42-char POLY_FUNDER_ADDRESS (Polymarket Profile address)."
        )
        return False, f"Collateral balance is ${usdc:.2f} (need USDC on Polymarket / Polygon).{hint}"
    addr = ""
    try:
        addr = poly.get_address() or ""
    except Exception:
        pass
    return True, f"OK — wallet {addr[:10]}… USDC≈${usdc:.2f}"


def _preflight_zero_collateral_hint(poly: ClobClient) -> str:
    """Explain common misconfig: private key pasted as funder, or missing proxy funder."""
    try:
        signer = poly.signer
        b = poly.builder
        sig_type = getattr(b, "sig_type", None)
        funder = getattr(b, "funder", None) or ""
        eoa = signer.address() if signer else ""
    except Exception:
        return ""
    parts = []
    if eoa and funder and eoa.lower() == funder.lower() and sig_type in (1, 2):
        parts.append(
            " CLOB is querying your signer EOA; Polymarket cash is usually on a proxy. "
            "Set POLY_FUNDER_ADDRESS to the 42-char Address on Polymarket Profile (not a private key)."
        )
    if eoa and funder and eoa.lower() != funder.lower():
        parts.append(
            f" Signer {eoa[:8]}… vs funder {str(funder)[:8]}…. If balance stays $0, "
            "POLY_PRIVATE_KEY must be the key Polymarket gave you for API trading, and "
            "POLY_SIGNATURE_TYPE must match login (1=email/Magic, 2=browser wallet/Gnosis proxy). "
            "See https://docs.polymarket.com/trading/overview"
        )
    if not parts:
        parts.append(
            " Never put a 66-character hex (private key) in POLY_FUNDER_ADDRESS — only 42-char wallet/proxy addresses."
        )
    return "".join(parts)


def live_trading_error_hint(exc: BaseException) -> str:
    """
    Extra Telegram/log context for known Polymarket CLOB failures.
    Geo blocks use the egress IP of the host calling the API (often a VPS), not the user's home country.
    """
    msg = str(exc).lower()
    status: int | None = None
    err_blob = msg
    try:
        from py_clob_client.exceptions import PolyApiException

        if isinstance(exc, PolyApiException):
            status = exc.status_code
            em = exc.error_msg
            if isinstance(em, dict):
                err_blob = json.dumps(em, default=str).lower()
            elif em is not None:
                err_blob = str(em).lower()
    except ImportError:
        pass
    except Exception:
        pass

    combined = f"{msg} {err_blob}"
    if (status == 403 or "403" in msg) and (
        "region" in combined or "restricted" in combined or "trading restricted" in combined
    ):
        return (
            " Polymarket geoblock: POST /order is rejected from this server's IP (VPS/datacenter), "
            "not your personal country. Enabling trading in the UI does not change that check. "
            "See https://docs.polymarket.com/developers/CLOB/geoblock — run the bot from an allowed region "
            "or trade only from the website on an allowed network."
        )
    return ""


def live_telegram_alert(text: str) -> None:
    if not LIVE_ALERTS:
        return
    try:
        from helpers import send_telegram

        tok = os.environ.get("TELEGRAM_TOKEN", "")
        cid = os.environ.get("TELEGRAM_CHAT_ID", "")
        if tok and cid:
            send_telegram(tok, cid, text[:3500])
    except Exception as e:
        log.debug("live_telegram_alert: %s", e)


def _is_transient_http_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "429" in msg or "503" in msg or "502" in msg or "504" in msg:
        return True
    if "polyapiexception" in type(exc).__name__.lower():
        return "429" in msg or "5" in msg[:20]
    return False


def post_order_with_retry(poly: ClobClient, signed_order: Any, order_type: OrderType = OrderType.GTC) -> dict:
    """post_order with retries and exponential backoff on transient errors."""
    last: Exception | None = None
    delays = [0.0, 1.0, 3.0, 7.0]
    for i, d in enumerate(delays):
        if d:
            time.sleep(d)
        try:
            return poly.post_order(signed_order, order_type)
        except Exception as e:
            last = e
            if not _is_transient_http_error(e):
                raise
            log.warning("post_order transient error (attempt %d/%d): %s", i + 1, len(delays), e)
    assert last is not None
    raise last


def parse_order_status(resp: Any) -> tuple[str, float, float]:
    """
    Normalize get_order / post_order response. Returns (status_upper, size_matched, original_size).
    """
    if not isinstance(resp, dict):
        return "UNKNOWN", 0.0, 0.0
    st = (resp.get("status") or resp.get("order_status") or "UNKNOWN")
    if isinstance(st, str):
        st = st.upper()
    else:
        st = "UNKNOWN"
    sm = float(resp.get("size_matched") or resp.get("filled_size") or resp.get("filledSize") or 0)
    so = float(
        resp.get("original_size")
        or resp.get("size")
        or resp.get("originalSize")
        or resp.get("makerAmount")
        or 0
    )
    return st, sm, so


def poll_order_until_fill_or_resting(
    poly: ClobClient,
    order_id: str,
    *,
    attempts: int = 5,
    delay_s: float = 1.0,
) -> dict:
    """Poll get_order; return last response dict."""
    last: dict = {}
    for _ in range(max(1, attempts)):
        try:
            last = poly.get_order(order_id)
            if isinstance(last, dict):
                st, matched, _ = parse_order_status(last)
                if st in ("MATCHED", "FILLED", "COMPLETED") and matched > 0:
                    return last
                if st in ("CANCELLED", "CANCELED", "EXPIRED"):
                    return last
        except Exception as e:
            log.warning("get_order %s: %s", order_id[:12], e)
        time.sleep(delay_s)
    return last if isinstance(last, dict) else {}


def estimate_buy_fee_usd(price: float, size_shares: float, fee_rate_bps: int) -> float:
    """Taker fee on notional (approximate)."""
    if fee_rate_bps <= 0 or price <= 0 or size_shares <= 0:
        return 0.0
    notional = price * size_shares
    return round(notional * (fee_rate_bps / 10000.0), 4)


def sell_position(
    poly: ClobClient,
    *,
    token_id: str,
    shares: float,
    price: float,
    order_type: OrderType = OrderType.GTC,
) -> dict | None:
    """
    Place a SELL order for conditional shares. Returns post_order response or None.
    """
    if not token_id or shares <= 0 or price <= 0:
        return None
    args = OrderArgs(token_id=str(token_id), price=round(price, 4), size=round(shares, 4), side="SELL")
    try:
        signed = poly.create_order(args)
        return post_order_with_retry(poly, signed, order_type)
    except Exception as e:
        log.error("sell_position failed: %s", e)
        live_telegram_alert(f"LIVE SELL failed: {e}{live_trading_error_hint(e)}")
        return None


def sell_with_fallback(
    poly: ClobClient,
    *,
    token_id: str,
    shares: float,
    price: float,
) -> tuple[dict | None, str, float]:
    """
    Try FOK sell first. If unfilled, retry as GTC with a 2-cent price discount.
    Returns (response_or_None, status, matched_shares).
    """
    resp = sell_position(poly, token_id=token_id, shares=shares, price=price, order_type=OrderType.FOK)
    if resp:
        polled = poll_order_until_fill_or_resting(poly, resp.get("orderID") or resp.get("orderId") or "", attempts=4, delay_s=0.8)
        st, matched, _ = parse_order_status(polled if polled else resp)
        if matched > 0 or st in ("MATCHED", "FILLED", "COMPLETED"):
            return resp, st, matched

    fallback_price = round(max(price - 0.02, 0.01), 4)
    log.info("sell_with_fallback: FOK unfilled, retrying GTC @ %.4f (was %.4f)", fallback_price, price)
    resp2 = sell_position(poly, token_id=token_id, shares=shares, price=fallback_price, order_type=OrderType.GTC)
    if not resp2:
        return None, "UNFILLED", 0.0
    oid2 = resp2.get("orderID") or resp2.get("orderId") or ""
    polled2 = poll_order_until_fill_or_resting(poly, oid2, attempts=6, delay_s=1.5)
    st2, matched2, _ = parse_order_status(polled2 if polled2 else resp2)
    if matched2 <= 0 and st2 not in ("MATCHED", "FILLED", "COMPLETED"):
        try:
            poly.cancel(oid2)
        except Exception:
            pass
        live_telegram_alert(f"⚠ SELL FOK+GTC both failed for token {token_id[:16]}")
        return None, st2, 0.0
    return resp2, st2, matched2
