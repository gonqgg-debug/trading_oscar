"""
market_scanner.py
OpenClaw skill — corre cada 5 minutos via cron
Conecta Polymarket + Claude + ejecución de trades
"""

import json
import fcntl
from kraken_arb import start_kraken_feed, get_kraken_signal, check_latency_arb, ARB_MAX_TRADES_PER_SCAN
import os
import subprocess
import time
import logging
from datetime import datetime, timezone, timedelta

import requests
from anthropic import Anthropic
from py_clob_client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType

from memory import TradeMemory
from helpers import get_btc_spot, get_btc_delta, get_btc_momentum, get_btc_oracle, fetch_news_summary, send_telegram
from runtime_config import (
    control_status_summary,
    effective_risk,
    effective_weather,
    migrate_legacy_pause_file,
    new_trades_blocked,
    strategy_enabled,
)
from win_rate_check import check_and_maybe_improve
from market_cache import load_markets, refresh_cache
from live_utils import (
    fetch_collateral_usd,
    preflight_live,
    post_order_with_retry,
    poll_order_until_fill_or_resting,
    parse_order_status,
    estimate_buy_fee_usd,
    sell_position,
    sell_with_fallback,
    live_telegram_alert,
    live_trading_error_hint,
    fetch_conditional_balance_shares,
)


start_kraken_feed()

# Current Strategy Stack:
# 1. Weather NOAA (PRIMARY): Edges of 10-67% found consistently across 6 cities, 3 days ahead.
# 2. Kraken Latency Arb (SECONDARY): Fires on meaningful Kraken moves (USD + min %); capped per scan.
# 3. Pure Arb (PASSIVE): Engages when YES + NO < $0.985, rarely firing in liquid markets.

# Updates for status.json:
# - Strategy breakdown: {weather_signals: int, kraken_signals: int}
# - Top weather signals: Top 3 weather trades [{city, date, bucket, noaa_prob, market_price, edge, bet_size}]
# - Trial day: days since March 19, 2026
# - Trial bankroll: current paper bankroll
# - Trial P&L total: cumulative P&L
# - Open positions: [{market, entry_price, current_price, unrealized_pnl, strategy}]
# ─────────────────────────────────────────
# CONFIG — cargar desde variables de entorno
# ─────────────────────────────────────────
ANTHROPIC_API_KEY   = os.environ["ANTHROPIC_API_KEY"]
POLY_HOST           = "https://clob.polymarket.com"
POLY_PRIVATE_KEY    = os.environ["POLY_PRIVATE_KEY"]     # clave privada Polygon
POLY_API_KEY        = os.environ["POLY_API_KEY"]
POLY_API_SECRET     = os.environ["POLY_API_SECRET"]
POLY_API_PASSPHRASE = os.environ["POLY_API_PASSPHRASE"]
TELEGRAM_TOKEN      = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID    = os.environ["TELEGRAM_CHAT_ID"]
NEWS_API_KEY        = os.environ.get("NEWS_API_KEY", "")
TRADING_PAUSED     = os.environ.get("TRADING_PAUSED", "false").lower() == "true"

# Parámetros de estrategia
MIN_EDGE            = float(os.environ.get("MIN_EDGE", "0.04"))
MIN_CONFIDENCE      = float(os.environ.get("MIN_CONFIDENCE", "0.55"))
MAX_MARKETS_PER_SCAN = int(os.environ.get("MAX_MARKETS_PER_SCAN", "25"))
FORCE_ANALYZE_TOP_N = int(os.environ.get("FORCE_ANALYZE_TOP_N", "0"))
# BTC-only mode: only scan markets matching these keywords
BTC_ONLY_KEYWORDS   = [kw.lower() for kw in os.environ.get(
    "BTC_ONLY_KEYWORDS", "bitcoin,btc,$btc,xbt,₿"
).split(",") if kw.strip()]
ORACLE_KEYWORDS = [kw.strip().lower() for kw in os.environ.get("ORACLE_KEYWORDS", "btc,bitcoin,eth,ethereum,sol,solana").split(",") if kw.strip()]
PAPER_TRADING       = os.environ.get("PAPER_TRADING", "false").lower() == "true"
PAPER_BANKROLL      = float(os.environ.get("PAPER_BANKROLL", "1000.0"))
MAX_OPEN_POSITIONS  = int(os.environ.get("MAX_OPEN_POSITIONS", "10"))
MAX_DEPLOY_PCT      = float(os.environ.get("MAX_DEPLOY_PCT", "0.70"))
MIN_VOLUME_USD      = float(os.environ.get("MIN_VOLUME_USD", "100"))
MIN_BET_USD         = float(os.environ.get("MIN_BET_USD", "2.0"))
TAKE_PROFIT_PCT     = float(os.environ.get("TAKE_PROFIT_PCT", "0.90"))
STOP_LOSS_PCT       = float(os.environ.get("STOP_LOSS_PCT", "0.30"))
TIME_STOP_HOURS     = float(os.environ.get("TIME_STOP_HOURS", "72"))
# Tighter exits for BTC "up or down" micro markets (optional env overrides).
BTC_MICRO_TAKE_PROFIT_PCT = float(os.environ.get("BTC_MICRO_TAKE_PROFIT_PCT", "0.20"))
BTC_MICRO_STOP_LOSS_PCT = float(os.environ.get("BTC_MICRO_STOP_LOSS_PCT", "0.10"))
BTC_MICRO_TIME_STOP_HOURS = float(os.environ.get("BTC_MICRO_TIME_STOP_HOURS", "24"))
KELLY_FRACTION_MULT = float(os.environ.get("KELLY_FRACTION", "0.25"))
MAX_SINGLE_POSITION_USD = float(os.environ.get("MAX_SINGLE_POSITION_USD", "50"))
DAILY_DRAWDOWN_LIMIT_PCT = float(os.environ.get("DAILY_DRAWDOWN_LIMIT_PCT", "0.15"))
RESERVE_PCT         = float(os.environ.get("RESERVE_PCT", "0.30"))
DRAWDOWN_PAUSE_FILE = os.environ.get("DRAWDOWN_PAUSE_FILE", "/tmp/oscar_drawdown_pause")
MAX_DAILY_LOSS_USD = float(os.environ.get("MAX_DAILY_LOSS_USD", "0") or 0)
SCAN_LOCK_PATH = os.environ.get("SCAN_LOCK_PATH", "/tmp/polymarket_scan.lock")
LIVE_DRAWDOWN_BANKROLL_BASE = float(os.environ.get("LIVE_DRAWDOWN_BANKROLL_BASE", "1000") or 1000)

_weather_empty_scan_count = 0
_WEATHER_EMPTY_ALERT_THRESHOLD = 3

ARB_SUM_THRESHOLD   = float(os.environ.get("ARB_SUM_THRESHOLD", "0.985"))
MAX_ARB_USD         = float(os.environ.get("MAX_ARB_USD", "25.0"))
ARB_PRIMARY         = os.environ.get("ARB_PRIMARY", "true").lower() == "true"

STRATEGY_EXPOSURE_CAP = {
    "weather_noaa": float(os.environ.get("WEATHER_MAX_EXPOSURE_USD", "200")),
    "weather": float(os.environ.get("WEATHER_MAX_EXPOSURE_USD", "200")),
    "latency_arb": float(os.environ.get("LATENCY_ARB_MAX_EXPOSURE_USD", "300")),
    "pure_arb": float(os.environ.get("PURE_ARB_MAX_EXPOSURE_USD", "150")),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("market_scanner")


def _status_json_path() -> str:
    p = os.environ.get("STATUS_JSON_PATH", "").strip()
    if p:
        return p
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(root, "status.json")

# ─────────────────────────────────────────
# INIT CLIENTES
# ─────────────────────────────────────────
claude = Anthropic(api_key=ANTHROPIC_API_KEY)
memory = TradeMemory()


def get_bankroll_state(poly: ClobClient) -> dict:
    """Returns total bankroll, available cash, and exposure."""
    if PAPER_TRADING:
        er = effective_risk()
        total = er["paper_bankroll"]
        deploy_cap = total * MAX_DEPLOY_PCT
        exposure = float(
            memory.conn.execute(
                "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=1 AND resolved=0"
            ).fetchone()[0]
        )
        available = max(deploy_cap - exposure, 0.0)
        return {
            "total": total,
            "available": available,
            "exposure": exposure,
            "deploy_cap": deploy_cap,
        }
    usdc = fetch_collateral_usd(poly)
    exposure_live = float(
        memory.conn.execute(
            "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=0 AND resolved=0"
        ).fetchone()[0]
    )
    deploy_cap = max(usdc, 1.0) * MAX_DEPLOY_PCT
    available = max(deploy_cap - exposure_live, 0.0)
    return {
        "total": usdc,
        "available": available,
        "exposure": exposure_live,
        "deploy_cap": deploy_cap,
    }


def compute_kelly_stake(
    analysis: dict,
    market: dict,
    bankroll_state: dict,
    *,
    kelly_mult: float | None = None,
    max_single_usd: float | None = None,
) -> float:
    recommendation = analysis["recommendation"]
    if recommendation == "HOLD":
        return 0.0
    token_index = 0 if recommendation == "BUY_YES" else 1
    price = float(market["tokens"][token_index]["price"] or 0)
    if price <= 0 or price >= 1:
        return 0.0
    model_prob = analysis.get("probability", 0.5)
    if recommendation == "BUY_NO":
        model_prob = 1 - model_prob
    odds = (1 / max(price, 1e-6)) - 1
    if odds <= 0:
        return 0.0
    kelly = (model_prob * odds - (1 - model_prob)) / odds
    if kelly <= 0:
        return 0.0
    km = kelly_mult if kelly_mult is not None else KELLY_FRACTION_MULT
    cap = max_single_usd if max_single_usd is not None else MAX_SINGLE_POSITION_USD
    fraction = kelly * km
    total = bankroll_state.get("total", 0)
    available = bankroll_state.get("available", 0)
    max_allocation = total * max(0.0, 1.0 - RESERVE_PCT)
    exposure = bankroll_state.get("exposure", 0)
    room = max(max_allocation - exposure, 0)
    stake = min(fraction * total, available, room, cap)
    return max(stake, 0)

def _validated_poly_funder(raw: str | None) -> str | None:
    """
    POLY_FUNDER_ADDRESS must be a 20-byte Ethereum address (EOA or Polymarket proxy).
    Outcome token IDs look like 0x + 64 hex digits; if pasted here, CLOB signing fails with
    eth_utils \"Unknown format ... attempted to normalize\".
    """
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        from eth_utils import is_address, to_checksum_address
    except ImportError:
        return s
    if not s.startswith("0x"):
        s = "0x" + s
    if len(s) != 42:
        log.error(
            "POLY_FUNDER_ADDRESS has length %d (expected 42: 0x + 40 hex for a wallet). "
            "If this looks like a long hex string, you may have set a market token_id instead of "
            "your Polygon address — order signing will be skipped for funder; using signer only.",
            len(s),
        )
        return None
    if not is_address(s):
        log.error("POLY_FUNDER_ADDRESS is not a valid Ethereum address; using signer as funder.")
        return None
    return to_checksum_address(s)


def get_poly_client() -> ClobClient:
    """Inicializa ClobClient con autenticación Level 2 (API key + wallet)."""
    sig = int(os.environ.get("POLY_SIGNATURE_TYPE", "2"))
    raw_funder = (os.environ.get("POLY_FUNDER_ADDRESS") or "").strip() or None
    funder = _validated_poly_funder(raw_funder)
    client = ClobClient(
        host=POLY_HOST,
        chain_id=137,                    # Polygon mainnet
        key=POLY_PRIVATE_KEY,
        signature_type=sig,
        funder=funder,
    )
    # Derivar o crear API key si no existe
    try:
        client.set_api_creds(client.derive_api_key())
    except Exception:
        creds = client.create_api_key()
        client.set_api_creds(creds)
    return client

# ─────────────────────────────────────────
# SYSTEM PROMPT — cargado desde archivo
# ─────────────────────────────────────────
SYSTEM_PROMPT = open(
    os.path.join(os.path.dirname(__file__), "system_prompt.txt")
).read()

# ─────────────────────────────────────────
# CORE: analizar mercado con Claude
# ─────────────────────────────────────────
def analyze_market(market: dict, btc_price: float, btc_delta: float, btc_oracle: dict) -> dict | None:
    """
    Envía datos del mercado a Claude y parsea la respuesta JSON.
    Retorna dict con keys: probability, edge, recommendation, confidence, reasoning
    Retorna None si Claude no puede analizar (falta de contexto, error de parse, etc.)
    """
    question   = market.get("question", "")
    yes_price  = float(market["tokens"][0]["price"])
    no_price   = float(market["tokens"][1]["price"])
    btc_momentum = get_btc_momentum(last_n=3)
    news       = fetch_news_summary(question, NEWS_API_KEY)
    past_edge  = memory.get_past_edge(question)  # contexto histórico

    payload = {
        "market_question": question,
        "yes_price": round(yes_price, 4),
        "no_price": round(no_price, 4),
        "volume_24h_usd": market.get("volume24hr", 0),
        "btc_price": round(btc_price, 2),
        "btc_delta_5min_pct": round(btc_delta, 4),
        "btc_deltas_last3_pct": btc_momentum.get("deltas", []),
        "btc_volatility_last3": btc_momentum.get("volatility", 0.0),
        "btc_oracle_distribution": btc_oracle,
        "hour_utc": datetime.now(timezone.utc).hour,
        "news_summary": news,
        "past_performance_note": past_edge,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

    try:
        response = claude.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=600,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        )
        raw = response.content[0].text.strip()
        # Strip markdown if Claude wraps in code blocks
        if '```' in raw:
            import re
            match = re.search(r'\{[^{}]*\}', raw, re.DOTALL)
            if match:
                raw = match.group(0)
        # Strip backticks if Claude wraps in code block
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        # Strip trailing commas before closing braces/brackets (invalid JSON from Claude)
        import re as _re
        raw = _re.sub(r",\s*([}\]])", r"\1", raw)
        analysis = json.loads(raw)
        # Validar keys requeridas
        required = {"probability", "edge", "recommendation", "confidence", "reasoning"}
        if not required.issubset(analysis.keys()):
            log.warning(f"Claude response missing keys for: {question}")
            return None
        return analysis
    except json.JSONDecodeError as e:
        log.error(f"JSON parse error for market '{question}': {e}\nRaw: {raw}")
        return None
    except Exception as e:
        log.error(f"Claude API error: {e}")
        return None

# ─────────────────────────────────────────
# CORE: ejecutar trade
# ─────────────────────────────────────────
def place_trade(
    poly: ClobClient,
    market: dict,
    analysis: dict,
    stake_usd: float,
    *,
    strategy: str = "",
    claude_prob: float | None = None,
    market_prob_at_entry: float | None = None,
    std_used: float | None = None,
    bucket_type: str | None = None,
    city: str | None = None,
    weather_meta: str | None = None,
) -> dict | None:
    """
    Coloca una orden en Polymarket (real o paper según PAPER_TRADING).
    stake_usd es el tamaño nominal en USD.
    """
    recommendation = analysis["recommendation"]
    if recommendation == "HOLD" or stake_usd <= 0:
        return None

    mkt = market
    cid = market.get("condition_id") or ""

    # ── Position / exposure limits (paper + live) ──────────────────────
    p_flag = 1 if PAPER_TRADING else 0
    open_count = memory.conn.execute(
        "SELECT COUNT(*) FROM trades WHERE paper=? AND resolved=0", (p_flag,)
    ).fetchone()[0]
    if open_count >= MAX_OPEN_POSITIONS:
        log.info("REJECT trade: at MAX_OPEN_POSITIONS (%d)", MAX_OPEN_POSITIONS)
        return None

    current_exposure = float(memory.conn.execute(
        "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=? AND resolved=0", (p_flag,)
    ).fetchone()[0])
    # Same budget + deploy % as scan/Kelly: paper = effective paper_bankroll, live = Polymarket USDC
    _bs_cap = get_bankroll_state(poly)
    bankroll_now = float(_bs_cap.get("total") or 0.0)
    deploy_cap = float(_bs_cap.get("deploy_cap") or 0.0)
    if current_exposure + stake_usd > deploy_cap:
        log.info(
            "REJECT trade: exposure $%.2f + $%.2f would exceed %.0f%% deploy cap $%.2f (bankroll $%.2f)",
            current_exposure, stake_usd, MAX_DEPLOY_PCT * 100, deploy_cap, bankroll_now,
        )
        return None

    # ── Per-strategy exposure cap ────────────────────────────────────────
    strat_cap = STRATEGY_EXPOSURE_CAP.get(strategy)
    if strat_cap is not None and strat_cap > 0:
        p_flag = 1 if PAPER_TRADING else 0
        row = memory.conn.execute(
            "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=? AND resolved=0 AND LOWER(COALESCE(strategy,''))=?",
            (p_flag, strategy.lower()),
        ).fetchone()
        strat_exp = float(row[0]) if row else 0.0
        if strat_exp + stake_usd > strat_cap:
            log.info("REJECT trade: %s exposure $%.2f + $%.2f would exceed cap $%.2f", strategy, strat_exp, stake_usd, strat_cap)
            return None

    # ── CLOB validation (all strategies) ─────────────────────────────────
    if cid:
        try:
            cm = poly.get_market(cid)
            if cm.get("closed") or not cm.get("accepting_orders", False):
                clob_q = (cm.get("question") or "")[:60]
                log.warning("REJECT trade: cid %s closed/not accepting (q=%s)", cid[:20], clob_q)
                return None
            if strategy in ("weather_noaa", "weather"):
                weather_kw = (
                    "temperature", "temp", "fahrenheit", "°f",
                    "degrees", "degree", "highest", "high in", "low in",
                )
                if not any(kw in (cm.get("question") or "").lower() for kw in weather_kw):
                    log.warning("REJECT trade: cid %s not a weather market", cid[:20])
                    return None
            mkt = cm
        except Exception as e:
            log.warning("CID validation failed for %s: %s", cid[:20], e)
            return None

    if cid and (not market.get("tokens") or len(market.get("tokens", [])) < 2):
        try:
            mkt = poly.get_market(cid)
        except Exception as e:
            log.warning(f"get_market failed for {cid}: {e}")

    tokens = mkt.get("tokens") or []
    if len(tokens) < 2:
        log.error("place_trade: market missing tokens; cannot route order")
        return None

    token_index = 0 if recommendation == "BUY_YES" else 1
    price = float(tokens[token_index].get("price") or 0)
    size = round(stake_usd / max(price, 0.0001), 2)

    p_yes = float(tokens[0].get("price") or 0)
    p_no = float(tokens[1].get("price") or 0)
    model_p = analysis.get("probability")
    if model_p is None:
        model_p = 0.5
    if claude_prob is None:
        claude_prob = float(model_p) if recommendation == "BUY_YES" else float(1.0 - float(model_p))
    if market_prob_at_entry is None:
        market_prob_at_entry = p_yes if recommendation == "BUY_YES" else p_no

    is_paper = PAPER_TRADING
    if is_paper:
        paper_id = f"PAPER-{int(time.time() * 1000)}"
        log.info(f"[PAPER] {recommendation} {mkt.get('question', '')[:40]} @ {price:.4f} × {size} shares (${stake_usd:.2f})")
        memory.log_trade(
            question=mkt.get("question", ""),
            side=recommendation,
            entry_price=price,
            size_usd=stake_usd,
            order_id=paper_id,
            paper=True,
            condition_id=cid,
            strategy=strategy,
            claude_prob=claude_prob,
            market_prob_at_entry=market_prob_at_entry,
            std_used=std_used,
            bucket_type=bucket_type,
            city=city,
            weather_meta=weather_meta,
        )
        return {"paper": True, "order_id": paper_id, "price": price, "size": size}

    token_id = tokens[token_index].get("token_id")
    if not token_id:
        log.error("place_trade: missing token_id for live order")
        return None

    bankroll_state = get_bankroll_state(poly)
    ok_s, why = _live_stake_sanity(poly, stake_usd, bankroll_state)
    if not ok_s:
        log.warning("place_trade live sanity REJECT: %s", why)
        live_telegram_alert(f"LIVE order blocked: {why}")
        return None

    order_args = OrderArgs(
        token_id=token_id,
        price=price,
        size=size,
        side="BUY",
    )
    try:
        signed_order = poly.create_order(order_args)
        result = post_order_with_retry(poly, signed_order, OrderType.GTC)
        oid = result.get("orderID") or result.get("orderId") or ""
        if not oid:
            log.error("place_trade: no order id in response %s", result)
            return None
        polled = poll_order_until_fill_or_resting(poly, oid, attempts=5, delay_s=1.0)
        st, matched, orig = parse_order_status(polled if polled else result)
        if matched <= 0:
            log.warning("place_trade: zero fill after poll order=%s status=%s", oid[:16], st)
            try:
                poly.cancel(oid)
            except Exception:
                pass
            live_telegram_alert(f"LIVE BUY unfilled/cancelled {oid[:12]} status={st}")
            return None
        actual_shares = matched
        actual_size_usd = actual_shares * price
        fee_bps = 0
        try:
            fee_bps = int(poly.get_fee_rate_bps(str(token_id)))
        except Exception:
            pass
        fee_usd = estimate_buy_fee_usd(price, actual_shares, fee_bps)
        if orig > 0 and matched < orig - 1e-6:
            try:
                poly.cancel(oid)
            except Exception:
                pass
        try:
            memory.log_trade(
                question=mkt.get("question", ""),
                side=recommendation,
                entry_price=price,
                size_usd=actual_size_usd,
                order_id=oid,
                paper=False,
                condition_id=cid,
                strategy=strategy,
                claude_prob=claude_prob,
                market_prob_at_entry=market_prob_at_entry,
                std_used=std_used,
                bucket_type=bucket_type,
                city=city,
                weather_meta=weather_meta,
                fill_status=st,
                fee_usd=fee_usd,
            )
        except Exception as db_e:
            log.error("CRITICAL: live order %s filled but DB write failed: %s", oid[:16], db_e)
            live_telegram_alert(
                f"🚨 ORPHANED POSITION: order {oid[:16]} filled ${actual_size_usd:.2f} but log_trade failed: {db_e}"
            )
        log.info(
            "Order placed: %s %s @ %.4f × %.2f ($%.2f) fill=%s",
            recommendation,
            mkt.get("question", "")[:40],
            price,
            actual_shares,
            actual_size_usd,
            st,
        )
        live_telegram_alert(
            f"LIVE BUY {recommendation} ${actual_size_usd:.2f} @ {price:.3f} ×{actual_shares:.1f} [{st}]"
        )
        return {**result, "orderID": oid, "filled_size": actual_shares, "fill_status": st}
    except Exception as e:
        log.error("Order failed: %s", e)
        msg = str(e)
        hint = live_trading_error_hint(e)
        if "Unknown format" in msg and "attempted to normalize" in msg:
            hint += (
                " Fix POLY_FUNDER_ADDRESS in .env: use your Polygon wallet (0x + 40 hex), "
                "not a market token_id (0x + 64 hex)."
            )
        live_telegram_alert(f"LIVE BUY failed: {e}{hint}")
        return None



def _get_current_token_price(condition_id: str, side: str) -> float | None:
    """Fetch token price from CLOB /markets (aggregate field on token; often mid/last, not a guaranteed sell fill)."""
    try:
        r = requests.get(POLY_HOST + "/markets", params={"condition_id": condition_id}, timeout=10)
        r.raise_for_status()
        data = r.json().get("data", [])
        if not data:
            return None
        m = data[0]
        tokens = m.get("tokens", [])
        if len(tokens) < 2:
            return None
        if side == "BUY_YES":
            return float(tokens[0].get("price") or 0)
        if side == "BUY_NO":
            return float(tokens[1].get("price") or 0)
        return None
    except Exception:
        return None


def _get_executable_exit_price(condition_id: str, side: str, poly: ClobClient) -> float | None:
    """
    Price for marking a paper *exit* (selling the long token). Prefer CLOB /price side=SELL
    (best bid). Falls back to /markets token price, which can be optimistic vs what you
    could actually sell for (mid/ask-like aggregates).
    """
    idx = 0 if side == "BUY_YES" else 1 if side == "BUY_NO" else -1
    if idx < 0:
        return None
    try:
        m = poly.get_market(condition_id)
        tokens = m.get("tokens") or []
        if len(tokens) <= idx:
            return _get_current_token_price(condition_id, side)
        tid = tokens[idx].get("token_id")
        if tid:
            r = requests.get(
                POLY_HOST + "/price",
                params={"token_id": tid, "side": "SELL"},
                timeout=10,
            )
            if r.ok:
                j = r.json()
                p = j.get("price") if isinstance(j, dict) else None
                if p is not None:
                    out = float(p)
                    if out > 0:
                        return out
    except Exception:
        pass
    return _get_current_token_price(condition_id, side)


def check_and_close_positions(poly: ClobClient) -> list[dict]:
    """
    Auto-exit TP/SL/time-stop for non-weather positions. Paper: DB-only resolve.
    Live: SELL via CLOB (FOK at bid) then resolve on fill.
    """
    closed = []
    now = datetime.now(timezone.utc)
    for t in memory.get_all_open_trades():
        try:
            is_paper = bool(t.get("paper", True))
            if PAPER_TRADING and not is_paper:
                continue
            if not PAPER_TRADING and is_paper:
                continue

            strat = (t.get("strategy") or "").lower()
            if strat in ("weather_noaa", "weather"):
                continue
            qpos = (t.get("question") or "").lower()
            is_btc_micro = "up or down" in qpos
            tp_pct = BTC_MICRO_TAKE_PROFIT_PCT if is_btc_micro else TAKE_PROFIT_PCT
            sl_pct = BTC_MICRO_STOP_LOSS_PCT if is_btc_micro else STOP_LOSS_PCT
            time_stop_h = BTC_MICRO_TIME_STOP_HOURS if is_btc_micro else TIME_STOP_HOURS
            side = (t.get("side") or "").upper()
            entry = float(t.get("entry_price") or 0)
            size_usd = float(t.get("size_usd") or 0)
            cid = t.get("condition_id") or ""
            if entry <= 0 or size_usd <= 0 or not cid:
                continue

            curr = _get_executable_exit_price(cid, side, poly)
            if curr is None or curr <= 0:
                continue

            shares = size_usd / entry
            value = shares * curr
            pnl = value - size_usd
            pnl_pct = pnl / size_usd

            ts = datetime.fromisoformat((t.get("ts") or "").replace("Z", "+00:00"))
            age_h = (now - ts).total_seconds() / 3600

            should_close = False
            reason = ""
            if pnl_pct >= tp_pct:
                should_close = True
                reason = f"TP {pnl_pct:.0%}"
            elif pnl_pct <= -sl_pct:
                should_close = True
                reason = f"SL {pnl_pct:.0%}"
            elif age_h >= time_stop_h:
                should_close = True
                reason = f"TIME {age_h:.1f}h"

            if not should_close:
                continue

            oid = t.get("order_id")
            if is_paper:
                memory.resolve_trade(oid, outcome="CLOSED", pnl_usd=round(pnl, 2), exit_price=curr)
                closed.append(
                    {
                        "order_id": oid,
                        "pnl_usd": round(pnl, 2),
                        "pnl_pct": round(pnl_pct, 4),
                        "reason": reason,
                    }
                )
                continue

            idx = 0 if side == "BUY_YES" else 1
            try:
                m = poly.get_market(cid)
                tok = (m.get("tokens") or [])[idx]
                tid = tok.get("token_id")
            except Exception as fetch_e:
                log.warning("live exit: get_market(%s) failed: %s", str(cid)[:20], fetch_e)
                tid = None
            if not tid:
                log.warning("live exit: no token_id for cid=%s order=%s — position stuck", str(cid)[:20], str(oid)[:16])
                live_telegram_alert(f"⚠ EXIT stuck: no token_id for {str(cid)[:20]}")
                continue
            sell_r, st, matched = sell_with_fallback(poly, token_id=str(tid), shares=shares, price=curr)
            if not sell_r or (matched <= 0 and st not in ("MATCHED", "FILLED", "COMPLETED")):
                log.warning("live exit: sell not filled for %s (FOK+GTC fallback exhausted)", str(oid)[:16])
                continue
            exit_px = curr
            value_f = matched * exit_px if matched > 0 else value
            pnl_f = value_f - size_usd
            row_fee = memory.conn.execute(
                "SELECT COALESCE(fee_usd,0) FROM trades WHERE order_id=?", (oid,)
            ).fetchone()
            fee_ent = float(row_fee[0] or 0) if row_fee else 0.0
            pnl_f -= fee_ent
            memory.resolve_trade(
                oid,
                outcome=f"LIVE_{reason}",
                pnl_usd=round(pnl_f, 2),
                exit_price=exit_px,
            )
            closed.append(
                {
                    "order_id": oid,
                    "pnl_usd": round(pnl_f, 2),
                    "pnl_pct": round(pnl_pct, 4),
                    "reason": reason,
                }
            )
            live_telegram_alert(
                f"LIVE EXIT {reason} PnL ${pnl_f:.2f} — {t.get('question', '')[:45]}"
            )
        except Exception:
            continue

    return closed



def try_arb_trade(
    poly: ClobClient,
    market: dict,
    bankroll_state: dict,
    *,
    log_scan=None,
) -> dict | None:
    """
    Pure arbitrage: if YES+NO < threshold, buy both sides for risk-free payoff (ignoring execution risk).
    Returns a summary dict if opportunity exists (executed or not).
    Optional log_scan(**kwargs) -> memory.log_decision fields (no scan_ts/strategy).
    """
    q = (market.get("question") or "")[:500]
    cid = market.get("condition_id") or ""

    def ls(decision: str, reason: str, **kw):
        if log_scan:
            log_scan(question=q, market_id=cid, decision=decision, reason=reason, **kw)

    if not strategy_enabled("pure_arb"):
        return None
    halted, _ = new_trades_blocked(
        trading_paused_env=TRADING_PAUSED, drawdown_halt=drawdown_pause_active()
    )
    if halted:
        ls("SKIP", "pure_arb internal: new_trades_blocked (drawdown or pause)")
        return None
    try:
        tokens = market.get('tokens', [])
        if len(tokens) < 2:
            ls("SKIP", "pure_arb: fewer than 2 outcome tokens")
            return None
        yes_p = float(tokens[0].get('price') or 0)
        no_p  = float(tokens[1].get('price') or 0)
        if yes_p <= 0 or no_p <= 0:
            ls("SKIP", f"pure_arb: invalid token prices yes={yes_p} no={no_p}")
            return None
        s = yes_p + no_p
        if s >= ARB_SUM_THRESHOLD:
            ls(
                "SKIP",
                f"YES+NO sum {s:.4f} >= ARB_SUM_THRESHOLD {ARB_SUM_THRESHOLD} (no arb)",
                edge=1.0 - s,
                market_prob=yes_p,
                meta={"yes": yes_p, "no": no_p, "sum": s},
            )
            return None

        edge = 1.0 - s
        # capacity under bankroll rules
        total = bankroll_state.get('total', 0.0)
        exposure = bankroll_state.get('exposure', 0.0)
        room = max((total * max(0.0, 1.0 - RESERVE_PCT)) - exposure, 0.0)
        avail = bankroll_state.get('available', 0.0)
        stake_total = min(MAX_ARB_USD, room, avail)

        # Even if we can't execute, log the opportunity
        info = {
            'question': market.get('question','')[:120],
            'condition_id': market.get('condition_id',''),
            'yes_price': round(yes_p, 4),
            'no_price': round(no_p, 4),
            'sum': round(s, 4),
            'arb_edge': round(edge, 4),
            'stake_usd': round(stake_total, 2),
            'executed': False,
        }

        if stake_total < 2.0:
            ls(
                "SIGNAL",
                f"Arb edge {edge:.4f} but stake_total ${stake_total:.2f} < $2 (cannot execute)",
                edge=edge,
                market_prob=yes_p,
                bet_size=stake_total,
                meta={"sum": s, "yes": yes_p, "no": no_p},
            )
            return info

        # Buy equal shares of YES and NO by splitting stake proportional to price
        stake_yes = stake_total * (yes_p / s)
        stake_no  = stake_total * (no_p / s)

        a_yes = {'recommendation': 'BUY_YES'}
        a_no  = {'recommendation': 'BUY_NO'}
        r1 = place_trade(poly, market, a_yes, stake_yes, strategy="pure_arb")
        r2 = place_trade(poly, market, a_no, stake_no, strategy="pure_arb")
        if r1 and r2:
            info['executed'] = True
            bankroll_state['available'] = max(bankroll_state.get('available',0)-stake_total, 0)
            bankroll_state['exposure'] = bankroll_state.get('exposure',0) + stake_total
            ls(
                "TRADE",
                f"Pure arb executed stake=${stake_total:.2f} edge={edge:.4f} sum={s:.4f}",
                edge=edge,
                market_prob=yes_p,
                bet_size=stake_total,
                meta={"yes": yes_p, "no": no_p, "sum": s},
            )
        else:
            ls(
                "SKIP",
                f"Arb opportunity edge={edge:.4f} but place_trade failed (r1={bool(r1)} r2={bool(r2)})",
                edge=edge,
                market_prob=yes_p,
                bet_size=stake_total,
                meta={"sum": s},
            )
        return info
    except Exception as ex:
        ls("SKIP", f"pure_arb exception: {ex!r}"[:500])
        return None

# ─────────────────────────────────────────
# FILTRO: mercados relevantes
# ─────────────────────────────────────────
def _priority_score(market: dict) -> float:
    """
    Score a market for prioritization. Higher = scanned first.
    Primary: shortest time-to-close (most urgent markets first).
    Secondary: 24h volume (more liquid = better fills).
    """
    end_date_str = market.get("end_date_iso", "")
    urgency = 0.0
    if end_date_str:
        try:
            end = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
            hours_left = max((end - datetime.now(timezone.utc)).total_seconds() / 3600, 0.01)
            # Invert: fewer hours = higher score. Cap at 168h (1 week).
            urgency = max(0, (168 - hours_left)) * 1000
        except Exception:
            pass

    volume = float(market.get("volume24hr") or 0)
    return urgency + volume


def filter_markets(markets: list) -> list:
    """
    BTC-only filter for short-term markets (≤24h).
    Requirements:
      - accepting_orders
      - question mentions BTC/Bitcoin
      - resolves within next 24 hours
      - price between 0.05 and 0.95
    """
    filtered = []
    now = datetime.now(timezone.utc)

    for m in markets:
        try:
            if not m.get("accepting_orders", False):
                continue
            question = m.get("question", "")
            if question.startswith("arch"):
                continue
            q_lower = question.lower()
            mtype = (m.get("market_type") or "")
            if mtype.startswith("micro"):
                if not any(kw in q_lower for kw in BTC_ONLY_KEYWORDS):
                    continue
            elif mtype == "oracle" or mtype == "level":
                if not any(kw in q_lower for kw in ORACLE_KEYWORDS):
                    continue
            else:
                if not any(kw in q_lower for kw in BTC_ONLY_KEYWORDS):
                    continue
            end_date_str = m.get("end_date_iso", "")
            if not end_date_str:
                continue
            end = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
            hours_left = (end - now).total_seconds() / 3600
            if hours_left < 0 or hours_left > 24:
                continue
            tokens = m.get("tokens", [])
            if len(tokens) < 2:
                continue
            yes_p = float(tokens[0].get("price", 0) or 0)
            if yes_p < 0.05 or yes_p > 0.95:
                continue
            vol = m.get("volume") or m.get("volume24hr") or 0
            try:
                vol_f = float(vol)
            except (TypeError, ValueError):
                vol_f = 0.0
            if vol_f < MIN_VOLUME_USD:
                continue
            filtered.append(m)
        except (ValueError, KeyError, Exception):
            continue

    filtered.sort(key=_priority_score, reverse=True)
    return filtered[:MAX_MARKETS_PER_SCAN]

# ─────────────────────────────────────────
# ORCHESTRATOR EVENT SYSTEM
# ─────────────────────────────────────────
LOGS_DIR = os.path.join(os.path.dirname(__file__), "../../logs")

def emit_event(text: str, summary: dict) -> None:
    """
    Write JSON summary to disk and fire an openclaw system event
    so the orchestrator (Oscar) wakes up and reports to Telegram.
    Fires async (Popen) to avoid blocking the scan loop.
    """
    os.makedirs(LOGS_DIR, exist_ok=True)
    summary_path = os.path.join(LOGS_DIR, "last_scan.json")
    with open(summary_path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    try:
        subprocess.Popen(
            ["openclaw", "system", "event", "--text", text, "--mode", "now"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info(f"Event fired: {text}")
    except Exception as e:
        log.warning(f"Failed to fire openclaw event: {e}")

# ─────────────────────────────────────────
# PAPER RESOLUTION: micro markets
# ─────────────────────────────────────────

def _micro_slug_from_question(question: str) -> str | None:
    """Derive Gamma event slug from question title like '... - March 18, 6:15PM-6:30PM ET'."""
    try:
        import re
        from zoneinfo import ZoneInfo
        m = re.search(r"-\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{1,2}:\d{2})(AM|PM)-(\d{1,2}:\d{2})(AM|PM)\s*ET", question)
        if not m:
            return None
        month_s, day_s, t1, ap1, t2, ap2 = m.groups()
        month_map = {"January":1,"February":2,"March":3,"April":4,"May":5,"June":6,"July":7,"August":8,"September":9,"October":10,"November":11,"December":12}
        month = month_map.get(month_s)
        if not month:
            return None
        day = int(day_s)
        year = datetime.now(timezone.utc).year

        def parse_hm(hm, ap):
            hh, mm = map(int, hm.split(":"))
            if ap == "PM" and hh != 12:
                hh += 12
            if ap == "AM" and hh == 12:
                hh = 0
            return hh, mm

        h1, m1 = parse_hm(t1, ap1)
        h2, m2 = parse_hm(t2, ap2)
        tz = ZoneInfo("America/New_York")
        start = datetime(year, month, day, h1, m1, tzinfo=tz)
        end = datetime(year, month, day, h2, m2, tzinfo=tz)
        if end <= start:
            end = end + timedelta(days=1)

        dur_min = int((end - start).total_seconds() / 60)
        if dur_min <= 7:
            step = 300
            prefix = "btc-updown-5m-"
        else:
            step = 900
            prefix = "btc-updown-15m-"

        end_utc = end.astimezone(timezone.utc)
        ts = int(end_utc.timestamp())
        ts = (ts // step) * step
        return prefix + str(ts)
    except Exception:
        return None


def _resolve_micro_outcome_by_slug(slug: str) -> str | None:
    """Return winning outcome label ('Up'/'Down') by reading Gamma outcomePrices (1/0)."""
    try:
        r = requests.get('https://gamma-api.polymarket.com/events', params={'slug': slug}, timeout=10)
        r.raise_for_status()
        arr = r.json()
        if not arr:
            return None
        m = (arr[0].get('markets') or [None])[0]
        if not m:
            return None
        outcomes = m.get('outcomes')
        prices = m.get('outcomePrices')
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(prices, str):
            prices = json.loads(prices)
        if not outcomes or not prices or len(outcomes) < 2 or len(prices) < 2:
            return None
        if float(prices[0]) >= 0.99:
            return outcomes[0]
        if float(prices[1]) >= 0.99:
            return outcomes[1]
        return None
    except Exception:
        return None


def resolve_paper_micro_trades() -> list[dict]:
    """Resolve paper BTC micro trades using Gamma outcomes once markets close."""
    if not PAPER_TRADING:
        return []

    resolved = []
    for t in memory.get_all_open_trades():
        q = (t.get('question') or '')
        if 'up or down' not in q.lower():
            continue
        slug = _micro_slug_from_question(q)
        if not slug:
            continue
        winner = _resolve_micro_outcome_by_slug(slug)
        if not winner:
            continue

        side = (t.get('side') or '').upper()
        entry = float(t.get('entry_price') or 0)
        stake = float(t.get('size_usd') or 0)
        if entry <= 0 or stake <= 0:
            continue

        shares = stake / entry
        won = (side == 'BUY_YES' and winner.lower() == 'up') or (side == 'BUY_NO' and winner.lower() == 'down')
        pnl = (shares * (1 - entry)) if won else (-stake)
        memory.resolve_trade(t.get('order_id'), outcome=winner, pnl_usd=round(pnl, 2), exit_price=(1.0 if won else 0.0))
        resolved.append({'order_id': t.get('order_id'), 'winner': winner, 'pnl_usd': round(pnl,2), 'slug': slug})

    return resolved


def resolve_settled_paper_trades(poly: ClobClient) -> list[dict]:
    """Resolve paper trades when CLOB token prices show YES/NO ~1: BTC micro (up or down) and weather strategies."""
    if not PAPER_TRADING:
        return []
    resolved = []
    for t in list(memory.get_all_open_trades()):
        if not t.get("paper", True):
            continue
        q = (t.get("question") or "").lower()
        strat = (t.get("strategy") or "").lower()
        is_micro = "up or down" in q
        is_weather = strat in ("weather", "weather_noaa")
        if not is_micro and not is_weather:
            continue
        cid = t.get("condition_id") or ""
        if not cid:
            continue
        try:
            m = poly.get_market(cid)
        except Exception:
            continue
        tok = m.get("tokens") or []
        if len(tok) < 2:
            continue
        py = float(tok[0].get("price") or 0)
        pn = float(tok[1].get("price") or 0)
        if py < 0.98 and pn < 0.98:
            continue
        yes_wins = py >= pn
        side = (t.get("side") or "").upper()
        entry = float(t.get("entry_price") or 0)
        stake = float(t.get("size_usd") or 0)
        if entry <= 0 or stake <= 0:
            continue
        shares = stake / entry
        if side == "BUY_YES":
            won = yes_wins
            exit_p = 1.0 if yes_wins else 0.0
        elif side == "BUY_NO":
            won = not yes_wins
            exit_p = 1.0 if won else 0.0
        else:
            continue
        resolved_outcome = 1 if yes_wins else 0
        pnl = shares * exit_p - stake
        oid = t.get("order_id")
        label = "YES" if yes_wins else "NO"
        memory.resolve_trade(
            oid,
            outcome=f"SETTLED_{label}",
            pnl_usd=round(pnl, 2),
            exit_price=exit_p,
            resolved_outcome=resolved_outcome,
        )
        resolved.append({"order_id": oid, "pnl_usd": round(pnl, 2), "outcome": label})
    return resolved


def drawdown_pause_active() -> bool:
    return os.path.isfile(DRAWDOWN_PAUSE_FILE)


def check_daily_drawdown_and_maybe_pause(poly: ClobClient | None = None) -> None:
    er = effective_risk()
    since = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    if PAPER_TRADING:
        row = memory.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1 AND ts >= ?", (since,)
        ).fetchone()
        limit_usd = abs(er["daily_drawdown_limit_pct"]) * er["paper_bankroll"]
    else:
        row = memory.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1 AND paper=0 AND ts >= ?",
            (since,),
        ).fetchone()
        base = LIVE_DRAWDOWN_BANKROLL_BASE
        if poly is not None:
            try:
                base = max(fetch_collateral_usd(poly), 100.0)
            except Exception:
                pass
        limit_usd = abs(er["daily_drawdown_limit_pct"]) * base
    pnl = float(row[0] or 0)
    if pnl <= -limit_usd and not drawdown_pause_active():
        try:
            with open(DRAWDOWN_PAUSE_FILE, "w") as f:
                f.write(datetime.now(timezone.utc).isoformat())
        except OSError:
            pass
        send_telegram(
            TELEGRAM_TOKEN,
            TELEGRAM_CHAT_ID,
            f"<b>Daily drawdown limit</b>\nRealized P&amp;L today: ${pnl:.2f}\nLimit: -${limit_usd:.2f}\nTrading paused. Remove {DRAWDOWN_PAUSE_FILE} to resume.",
        )


def _daily_loss_cap_breached() -> bool:
    if MAX_DAILY_LOSS_USD <= 0:
        return False
    pnl = memory.get_realized_pnl_since_midnight_utc(paper_only=None)
    return pnl <= -MAX_DAILY_LOSS_USD


def _maybe_alert_daily_loss_cap_once() -> None:
    flag = "/tmp/oscar_max_daily_loss_alert_date"
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    try:
        if os.path.isfile(flag):
            with open(flag, encoding="utf-8") as f:
                if f.read().strip() == today:
                    return
        with open(flag, "w", encoding="utf-8") as f:
            f.write(today)
    except OSError:
        pass
    send_telegram(
        TELEGRAM_TOKEN,
        TELEGRAM_CHAT_ID,
        f"<b>Daily loss cap</b>\nRealized P&amp;L (UTC day) hit -${MAX_DAILY_LOSS_USD:.0f}. New trades blocked.",
    )


def _acquire_scan_lock():
    """Non-blocking exclusive lock; returns file handle or None if busy."""
    try:
        f = open(SCAN_LOCK_PATH, "w")
    except OSError as e:
        log.warning("Scan lock open failed: %s", e)
        return None
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("Another scan holds %s — skipping this run", SCAN_LOCK_PATH)
        f.close()
        return None
    f.write(str(os.getpid()))
    f.flush()
    return f


def _release_scan_lock(f) -> None:
    if f is None:
        return
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()
    except Exception:
        pass


def _live_stake_sanity(poly: ClobClient, stake_usd: float, bankroll_state: dict) -> tuple[bool, str]:
    if stake_usd > MAX_SINGLE_POSITION_USD:
        return False, f"stake ${stake_usd:.2f} > MAX_SINGLE_POSITION_USD"
    usdc = fetch_collateral_usd(poly)
    cap_after_reserve = usdc * max(0.0, 1.0 - RESERVE_PCT)
    if stake_usd > cap_after_reserve + 1e-6:
        return False, f"stake ${stake_usd:.2f} > USDC after reserve (${cap_after_reserve:.2f})"
    exp = float(bankroll_state.get("exposure", 0))
    deploy = float(bankroll_state.get("deploy_cap", usdc * max(0.0, 1.0 - RESERVE_PCT)))
    if exp + stake_usd > deploy + 1e-6:
        return False, f"deploy cap: exposure+stake would exceed ${deploy:.2f}"
    return True, ""


def resolve_live_trades(poly: ClobClient) -> list[dict]:
    """Resolve live (paper=0) positions when CLOB shows settled YES/NO."""
    resolved = []
    for t in list(memory.get_all_open_trades()):
        if t.get("paper", True):
            continue
        cid = t.get("condition_id") or ""
        if not cid:
            continue
        try:
            m = poly.get_market(cid)
        except Exception:
            continue
        cl = m.get("closed")
        if cl not in (True, 1, "true", "True", 1.0):
            continue
        tok = m.get("tokens") or []
        if len(tok) < 2:
            continue
        py = float(tok[0].get("price") or 0)
        pn = float(tok[1].get("price") or 0)
        if py < 0.98 and pn < 0.98:
            continue
        yes_wins = py >= pn
        side = (t.get("side") or "").upper()
        entry = float(t.get("entry_price") or 0)
        stake = float(t.get("size_usd") or 0)
        if entry <= 0 or stake <= 0:
            continue
        shares = stake / entry
        if side == "BUY_YES":
            won = yes_wins
            exit_p = 1.0 if yes_wins else 0.0
        elif side == "BUY_NO":
            won = not yes_wins
            exit_p = 1.0 if won else 0.0
        else:
            continue
        fee = float(
            memory.conn.execute(
                "SELECT COALESCE(fee_usd,0) FROM trades WHERE order_id=?", (t.get("order_id"),)
            ).fetchone()[0]
            or 0
        )
        resolved_outcome = 1 if yes_wins else 0
        pnl = shares * exit_p - stake - fee
        oid = t.get("order_id")
        label = "YES" if yes_wins else "NO"
        memory.resolve_trade(
            oid,
            outcome=f"LIVE_SETTLED_{label}",
            pnl_usd=round(pnl, 2),
            exit_price=exit_p,
            resolved_outcome=resolved_outcome,
        )
        resolved.append({"order_id": oid, "pnl_usd": round(pnl, 2)})
        live_telegram_alert(f"LIVE settled {label} PnL ${pnl:.2f} — {t.get('question', '')[:50]}")
    return resolved


def reconcile_live_open_positions(poly: ClobClient) -> list[str]:
    """Log warnings when DB open live size diverges from conditional token balance."""
    warnings = []
    for t in memory.get_all_open_trades():
        if t.get("paper", True):
            continue
        cid = t.get("condition_id") or ""
        side = (t.get("side") or "").upper()
        if not cid or side not in ("BUY_YES", "BUY_NO"):
            continue
        try:
            m = poly.get_market(cid)
            tok = m.get("tokens") or []
            idx = 0 if side == "BUY_YES" else 1
            if len(tok) <= idx:
                continue
            tid = tok[idx].get("token_id")
            on_chain = fetch_conditional_balance_shares(poly, str(tid or ""))
            if on_chain is None:
                continue
            entry = float(t.get("entry_price") or 0)
            stake = float(t.get("size_usd") or 0)
            if entry <= 0:
                continue
            expected = stake / entry
            if abs(on_chain - expected) > max(0.05 * expected, 1.0):
                msg = (
                    f"reconcile: {t.get('order_id', '')[:12]} expected_shares≈{expected:.2f} "
                    f"on_chain={on_chain:.2f}"
                )
                log.warning(msg)
                live_telegram_alert(f"⚠ {msg}")
                warnings.append(msg)
        except Exception as e:
            log.debug("reconcile skip: %s", e)
    return warnings


def _collapse_latency_arb_signals(signals: list) -> list:
    """BTC micro markets often share one Kraken window and identical Poly YES; collapse for status/UI."""
    non = [s for s in signals if s.get("strategy") != "latency_arb"]
    lat = [s for s in signals if s.get("strategy") == "latency_arb"]
    if not lat:
        return signals
    from collections import OrderedDict

    buckets: OrderedDict[tuple, list] = OrderedDict()
    for s in lat:
        key = (s.get("reasoning"), s.get("signal"), round(float(s.get("edge_pct") or 0), 2))
        buckets.setdefault(key, []).append(s)
    merged: list = []
    for grp in buckets.values():
        if len(grp) == 1:
            merged.append(grp[0])
        else:
            m = dict(grp[0])
            m["question"] = f"Bitcoin Up/Down ({len(grp)} windows · same Kraken snapshot)"
            m["latency_group_size"] = len(grp)
            merged.append(m)
    return non + merged


# ─────────────────────────────────────────
# MAIN SCAN LOOP
# ─────────────────────────────────────────
def scan_and_trade():
    """
    Función principal. OpenClaw la llama cada 5 minutos via cron.
    Oscar (orchestrator) receives events and decides what to relay to Telegram.
    Live scans use weather, plugin scanners, and arb paths; Claude analyze_market is for backtests only.
    This function does NOT send Telegram messages directly.
    """
    log.info("─── Starting market scan ───")
    migrate_legacy_pause_file()
    er_scan = effective_risk()
    ts = datetime.now(timezone.utc).isoformat()

    # Structured summary accumulated throughout the run
    summary = {
        "ts": ts,
        "btc_price": 0.0,
        "btc_delta": 0.0,
        "markets_scanned": 0,
        "trades_placed": 0,
        "arb": [],          # logged arb opportunities
        "arb_checks": [],   # last scan arb sums
        "signals": [],       # all analyzed signals (for dashboard)
        "notable": [],       # list of notable signals (edge > 0.15, trades, errors)
        "errors": [],
    }

    def sd(strategy: str, **kwargs):
        """Persist one scan_decisions row for dashboard audit trail."""
        try:
            memory.log_decision(scan_ts=ts, strategy=strategy, **kwargs)
        except Exception as e:
            log.debug("scan_decisions log skipped: %s", e)

    lock_f = _acquire_scan_lock()
    if lock_f is None:
        return
    try:
        try:
            poly = get_poly_client()
        except Exception as e:
            err = f"Polymarket client init failed: {e}"
            log.error(err)
            summary["errors"].append(err)
            emit_event(f"🚨 Bot error: {err}", summary)
            return

        if not PAPER_TRADING:
            ok_pf, msg_pf = preflight_live(poly)
            if not ok_pf:
                err = f"Live preflight failed: {msg_pf}"
                log.error(err)
                summary["errors"].append(err)
                send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, f"<b>Preflight</b>\n{msg_pf}")
                return
            log.info("Live preflight: %s", msg_pf)

        check_daily_drawdown_and_maybe_pause(poly)
        drawdown_halt = drawdown_pause_active()
        trade_halted, halt_reasons = new_trades_blocked(
            trading_paused_env=TRADING_PAUSED, drawdown_halt=drawdown_halt
        )
        if _daily_loss_cap_breached():
            trade_halted = True
            halt_reasons = halt_reasons + ["max_daily_loss_usd"]
            log.error("MAX_DAILY_LOSS_USD breached — blocking new trades")
            _maybe_alert_daily_loss_cap_once()
        if drawdown_halt:
            summary["drawdown_pause"] = True
            log.warning("Daily drawdown pause active — skipping new trades")
        if trade_halted:
            summary["trade_halt_reasons"] = halt_reasons
            log.warning("New trades halted: %s", ", ".join(halt_reasons))

        # 0. Resolve settled paper markets (CLOB/Gamma-backed prices)
        try:
            settled = resolve_settled_paper_trades(poly)
            if settled:
                summary["resolved_settled"] = settled
        except Exception as e:
            log.warning(f"Settled resolver error: {e}")

        if not PAPER_TRADING:
            try:
                lr = resolve_live_trades(poly)
                if lr:
                    summary["resolved_live"] = lr
            except Exception as e:
                log.warning("resolve_live_trades: %s", e)
        try:
            rw = reconcile_live_open_positions(poly)
            if rw:
                summary["reconcile_warnings"] = rw
        except Exception as e:
            log.debug("reconcile_live_open_positions: %s", e)

        # 0. Resolve closed paper micro trades (settlement)
        resolved_micro = resolve_paper_micro_trades()
        if resolved_micro:
            summary["resolved_micro"] = resolved_micro
    
        # 0. Auto-exit (paper mode)
        closed = check_and_close_positions(poly)
        if closed:
            summary["closed_positions"] = closed
    
        # 1. Market data
        btc_price = get_btc_spot()
        btc_delta = get_btc_delta()
        btc_momentum = get_btc_momentum(last_n=3)
        btc_oracle = get_btc_oracle()
        summary["btc_price"] = btc_price
        summary["btc_delta"] = btc_delta
        summary["btc_momentum"] = btc_momentum
        summary["btc_oracle"] = btc_oracle
    
        # 2. Load market universe from cache (refreshes automatically if >60min old)
        try:
            all_markets = load_markets(poly)
        except Exception as e:
            err = f"Failed to load markets: {e}"
            log.error(err)
            summary["errors"].append(err)
            emit_event(f"🚨 Bot error: {err}", summary)
            return
    
        if FORCE_ANALYZE_TOP_N > 0:
            markets = sorted(all_markets, key=_priority_score, reverse=True)[:FORCE_ANALYZE_TOP_N]
            summary["forced_analyze_top_n"] = FORCE_ANALYZE_TOP_N
        else:
            markets = filter_markets(all_markets)
        if not markets:
            log.info('No BTC short-term markets found — fetching one more page')
            extra = refresh_cache(poly, max_pages=3)
            if FORCE_ANALYZE_TOP_N > 0:
                markets = sorted(extra, key=_priority_score, reverse=True)[:FORCE_ANALYZE_TOP_N]
                summary["forced_analyze_top_n"] = FORCE_ANALYZE_TOP_N
            else:
                markets = filter_markets(extra)
            all_markets = extra
        summary["markets_scanned"] = len(markets)
        log.info(f"Scanning {len(markets)} markets (prioritized from {len(all_markets)} total)")
    
        trades_placed = 0
        bankroll_state = get_bankroll_state(poly)
        if bankroll_state.get("budget"):
            summary["budget"] = bankroll_state["budget"]
        available_bankroll = float(bankroll_state.get("available", 1000.0))
        weather_just_entered_cids: set[str] = set()

        if not PAPER_TRADING:
            usdc_mid = fetch_collateral_usd(poly)
            if usdc_mid <= 0:
                log.error("Mid-scan preflight: USDC balance is $%.2f — aborting trade placement", usdc_mid)
                live_telegram_alert(f"🚨 Mid-scan preflight failed: USDC=${usdc_mid:.2f}")
                trade_halted = True
    
        # ── Strategy 3: Weather NOAA ─────────────────────────────────────────
        try:
            from weather_scanner import (
                scan_weather_markets,
                check_weather_exits,
                build_weather_meta,
                maybe_refresh_weather_calibration,
            )
    
            if strategy_enabled("weather"):
                weather_markets = []
                try:
                    from weather_scanner import scan_weather_markets_advanced
                    weather_signals = scan_weather_markets_advanced(
                        poly, claude, available_bankroll, scan_ts=ts, memory=memory
                    ) or []
                    log.info("Advanced weather scan: %d signals", len(weather_signals))
                except Exception as we:
                    log.warning(f"Advanced weather scan failed: {we}")
                    weather_signals = []
                if not weather_signals:
                    try:
                        weather_raw = poly.get_markets(next_cursor="MA==")
                        weather_markets = [
                            m for m in weather_raw.get("data", [])
                            if any(kw in m.get("question", "").lower()
                                   for kw in ["temperature", "fahrenheit", "highest temp", "low temp"])
                            and m.get("accepting_orders", False)
                        ]
                        weather_signals = scan_weather_markets(
                            weather_markets, available_bankroll, scan_ts=ts, memory=memory
                        )
                    except Exception as e:
                        log.warning(f"Legacy weather fallback failed: {e}")
                global _weather_empty_scan_count
                if weather_signals:
                    _weather_empty_scan_count = 0
                else:
                    _weather_empty_scan_count += 1
                    if _weather_empty_scan_count >= _WEATHER_EMPTY_ALERT_THRESHOLD:
                        log.warning("Weather scan returned 0 signals for %d consecutive runs", _weather_empty_scan_count)
                        if _weather_empty_scan_count == _WEATHER_EMPTY_ALERT_THRESHOLD:
                            send_telegram(
                                TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                                f"⚠ Weather scan: 0 signals for {_weather_empty_scan_count} consecutive runs — API may be down",
                            )
                    summary["weather_empty_scans"] = _weather_empty_scan_count
                ew_w = effective_weather()
                cd_h = float(ew_w.get("reentry_cooldown_hours", 0) or 0)
                base_edge_req = float(ew_w.get("min_bucket_model_edge", 0.10))
                reentry_mult = float(ew_w.get("reentry_edge_multiplier", 1.5))
                for ws in weather_signals:
                    log.info(f"WEATHER SIGNAL: {ws.direction} | edge={ws.edge:.3f} | {ws.market_question[:50]}")
                    summary["signals"].append({
                        "question": ws.market_question[:80],
                        "signal": ws.direction,
                        "edge_pct": round(ws.edge * 100, 2),
                        "confidence": ws.noaa_prob,
                        "market_price": float(ws.market_price),
                        "market_pct": round(float(ws.market_price) * 100, 2),
                        "ev_per_dollar": ws.ev_per_dollar,
                        "bet_usd": ws.bet_size,
                        "strategy": "weather_noaa",
                        "reasoning": ws.reason,
                    })
                    # Only same-mode opens count (paper positions must not block live entries).
                    open_cids = [
                        t.get("condition_id")
                        for t in memory.get_all_open_trades()
                        if bool(t.get("paper", True)) == PAPER_TRADING
                    ]
                    if ws.market_id in open_cids:
                        log.info(f"SKIP duplicate position: {ws.market_question[:50]}")
                        sd(
                            "weather_noaa",
                            market_id=str(ws.market_id),
                            question=ws.market_question[:500],
                            decision="SKIP",
                            reason="Duplicate: open position already exists for this market",
                            edge=float(ws.edge),
                            model_prob=float(ws.noaa_prob),
                            market_prob=float(ws.market_price),
                            bet_size=float(ws.bet_size),
                        )
                        continue
    
                    if cd_h > 0:
                        last_ex = memory.last_weather_exit_ts(
                            ws.market_id, paper=PAPER_TRADING
                        )
                        if last_ex is not None:
                            now_utc = datetime.now(timezone.utc)
                            le = last_ex if last_ex.tzinfo else last_ex.replace(tzinfo=timezone.utc)
                            age_h = (now_utc - le).total_seconds() / 3600.0
                            if age_h < cd_h:
                                log.info(
                                    "SKIP weather re-entry: last WEATHER_EXIT %.2fh ago (cooldown %.1fh) | %s",
                                    age_h,
                                    cd_h,
                                    ws.market_question[:50],
                                )
                                sd(
                                    "weather_noaa",
                                    market_id=str(ws.market_id),
                                    question=ws.market_question[:500],
                                    decision="SKIP",
                                    reason=f"Re-entry cooldown: last exit {age_h:.2f}h ago < {cd_h:.1f}h required",
                                    edge=float(ws.edge),
                                    model_prob=float(ws.noaa_prob),
                                    market_prob=float(ws.market_price),
                                    bet_size=float(ws.bet_size),
                                )
                                continue
    
                    min_e_req = base_edge_req
                    ex_inf = memory.last_weather_exit_info(
                        ws.market_id, paper=PAPER_TRADING
                    )
                    if ex_inf and "forecast shift" in (ex_inf[1] or "").lower():
                        min_e_req *= reentry_mult
                    if float(ws.edge) < min_e_req:
                        log.info(
                            "SKIP weather: edge %.3f < required %.3f | %s",
                            float(ws.edge),
                            min_e_req,
                            ws.market_question[:50],
                        )
                        sd(
                            "weather_noaa",
                            market_id=str(ws.market_id),
                            question=ws.market_question[:500],
                            decision="SKIP",
                            reason=f"Edge {float(ws.edge):.3f} < required {min_e_req:.3f} (reentry mult applied after forecast-shift exit)",
                            edge=float(ws.edge),
                            model_prob=float(ws.noaa_prob),
                            market_prob=float(ws.market_price),
                            bet_size=float(ws.bet_size),
                        )
                        continue
    
                    if not trade_halted:
                        mkt = {
                            "condition_id": ws.market_id,
                            "question": ws.market_question,
                            "tokens": [
                                {"price": ws.market_price, "token_id": ""},
                                {"price": max(0.0, 1.0 - float(ws.market_price)), "token_id": ""},
                            ],
                        }
                        trade_result = place_trade(
                            poly,
                            mkt,
                            {
                                "recommendation": ws.direction,
                                "edge": ws.edge,
                                "confidence": ws.noaa_prob,
                                "reasoning": ws.reason,
                                "probability": ws.noaa_prob,
                            },
                            float(ws.bet_size),
                            strategy="weather_noaa",
                            claude_prob=float(ws.noaa_prob),
                            market_prob_at_entry=float(ws.market_price),
                            std_used=float(os.environ.get("WEATHER_TYPICAL_ERROR_F", "3.5")),
                            bucket_type=(ws.market_question[:80] if ws.market_question else None),
                            city=ws.city,
                            weather_meta=build_weather_meta(ws),
                        )
                        if trade_result:
                            trades_placed += 1
                            weather_just_entered_cids.add(str(ws.market_id))
                            available_bankroll = max(0.0, available_bankroll - float(ws.bet_size))
                            log.info(
                                "WEATHER %s TRADE: %s $%.2f | %s",
                                "PAPER" if PAPER_TRADING else "LIVE",
                                ws.direction,
                                float(ws.bet_size),
                                ws.market_question[:50],
                            )
                            sd(
                                "weather_noaa",
                                market_id=str(ws.market_id),
                                question=ws.market_question[:500],
                                decision="TRADE",
                                reason=f"{ws.direction} placed ${float(ws.bet_size):.2f}",
                                edge=float(ws.edge),
                                model_prob=float(ws.noaa_prob),
                                market_prob=float(ws.market_price),
                                bet_size=float(ws.bet_size),
                            )
                    else:
                        sd(
                            "weather_noaa",
                            market_id=str(ws.market_id),
                            question=ws.market_question[:500],
                            decision="SKIP",
                            reason="Trade halted (drawdown/pause/risk): " + ",".join(halt_reasons),
                            edge=float(ws.edge),
                            model_prob=float(ws.noaa_prob),
                            market_prob=float(ws.market_price),
                            bet_size=float(ws.bet_size),
                        )
            else:
                log.info("Weather strategy disabled in runtime_config — skipping new weather scans")
                sd(
                    "weather_noaa",
                    question="(scan-level)",
                    market_id="",
                    decision="SKIP",
                    reason="Weather strategy disabled in runtime_config",
                )
    
            # Check exits for open weather positions
            open_positions = memory.get_all_open_trades()
            weather_exits = check_weather_exits(open_positions, poly, skip_cids=weather_just_entered_cids)
            for exit_pos in weather_exits:
                log.info(f"WEATHER EXIT: {exit_pos['reason']}")
                is_paper_w = exit_pos.get("paper", True)
                if PAPER_TRADING and not is_paper_w:
                    continue
                if not PAPER_TRADING and is_paper_w:
                    continue
                try:
                    oid = exit_pos.get("order_id")
                    curr = exit_pos.get("current_price")
                    entry = float(exit_pos.get("entry_price") or 0)
                    size = float(exit_pos.get("size_usd") or 0)
                    side = (exit_pos.get("side") or "BUY_YES").upper()
                    cid = exit_pos.get("condition_id") or ""
                    if not (oid and curr is not None and entry > 0 and size > 0 and side == "BUY_YES"):
                        continue
                    shares = size / entry
                    if is_paper_w:
                        pnl = shares * float(curr) - size
                        memory.resolve_trade(
                            oid,
                            outcome=f"WEATHER_EXIT: {exit_pos.get('reason', '')[:220]}",
                            pnl_usd=round(pnl, 2),
                            exit_price=float(curr),
                        )
                        log.info(
                            "WEATHER PAPER CLOSE order=%s pnl=$%.2f exit=%.4f",
                            str(oid)[:16],
                            pnl,
                            float(curr),
                        )
                    else:
                        try:
                            m = poly.get_market(cid)
                        except Exception as fetch_e:
                            log.warning("WEATHER live exit: get_market(%s) failed: %s", str(cid)[:20], fetch_e)
                            continue
                        tid = (m.get("tokens") or [{}])[0].get("token_id")
                        if not tid:
                            log.warning("WEATHER live exit: no token_id for cid=%s order=%s — position stuck", str(cid)[:20], str(oid)[:16])
                            live_telegram_alert(f"⚠ WEATHER exit stuck: no token_id for {str(cid)[:20]}")
                            continue
                        sr, st, matched = sell_with_fallback(poly, token_id=str(tid), shares=shares, price=float(curr))
                        if not sr or (matched <= 0 and st not in ("MATCHED", "FILLED", "COMPLETED")):
                            log.warning("WEATHER live sell not filled for %s (FOK+GTC fallback exhausted)", str(oid)[:16])
                            continue
                        row_fee = memory.conn.execute(
                            "SELECT COALESCE(fee_usd,0) FROM trades WHERE order_id=?", (oid,)
                        ).fetchone()
                        fee_ent = float(row_fee[0] or 0) if row_fee else 0.0
                        pnl = shares * float(curr) - size - fee_ent
                        memory.resolve_trade(
                            oid,
                            outcome=f"WEATHER_EXIT: {exit_pos.get('reason', '')[:220]}",
                            pnl_usd=round(pnl, 2),
                            exit_price=float(curr),
                        )
                        live_telegram_alert(
                            f"LIVE WEATHER EXIT PnL ${pnl:.2f} — {exit_pos.get('question', '')[:40]}"
                        )
                except Exception as ex:
                    log.warning("WEATHER exit failed: %s", ex)
    
            try:
                maybe_refresh_weather_calibration()
            except Exception as cal_e:
                log.debug("weather calibration refresh: %s", cal_e)
    
        except Exception as e:
            log.warning(f"Weather scan error: {e}")
        # ── End Weather ───────────────────────────────────────────────────────────
    
        try:
            from scanner_plugins import all_registered
    
            for scanner in all_registered():
                try:
                    for sig in scanner.scan(poly, claude, available_bankroll, all_markets):
                        summary["signals"].append(sig)
                except Exception as ex:
                    log.warning(f"Scanner {getattr(scanner, 'name', '?')}: {ex}")
        except Exception as e:
            log.warning(f"Plugin scanners: {e}")
    
        latency_arb_kraken = get_kraken_signal() if strategy_enabled("latency_arb") else None
        latency_arb_placed_this_scan = 0

        if strategy_enabled("latency_arb") and latency_arb_kraken and latency_arb_kraken.get("signal") == "NONE":
            sd(
                "latency_arb",
                market_id="",
                question=f"(all {len(markets)} markets)",
                decision="SKIP",
                reason=f"Kraken signal NONE — BTC move ${latency_arb_kraken.get('move_usd', 0):.1f} "
                       f"({latency_arb_kraken.get('move_pct', 0):.4f}%) | "
                       f"ticks={latency_arb_kraken.get('ticks_in_window', 0)} "
                       f"stale={latency_arb_kraken.get('stale', False)}",
            )
            kraken_is_none = True
        else:
            kraken_is_none = False

        for market in markets:
            question = market.get("question", "")
            log.info(f"Analyzing: {question[:60]}")
    
            # 2.4 Arb check (log YES/NO sums)
            try:
                y=float(market.get("tokens",[])[0].get("price") or 0)
                n=float(market.get("tokens",[])[1].get("price") or 0)
                summary["arb_checks"].append({"question": question[:120], "yes": round(y,4), "no": round(n,4), "sum": round(y+n,4)})
            except Exception:
                pass
    
            # 2.5 Strategy 1: pure arbitrage (YES+NO < threshold)
            if strategy_enabled("pure_arb"):
                arb = try_arb_trade(
                    poly,
                    market,
                    bankroll_state,
                    log_scan=lambda **kw: sd("pure_arb", **kw),
                )
            else:
                sd(
                    "pure_arb",
                    market_id=market.get("condition_id") or "",
                    question=question[:500],
                    decision="SKIP",
                    reason="pure_arb disabled in runtime_config",
                )
                arb = None
            if arb:
                summary["arb"].append(arb)
                if arb.get("executed"):
                    trades_placed += 2
                if ARB_PRIMARY:
                    continue
    
            # 2.6 Strategy 2: Kraken latency arb
            if strategy_enabled("latency_arb") and not kraken_is_none:
                kraken_arb_result = check_latency_arb(
                    market,
                    latency_arb_kraken,
                    log_decision=lambda **kw: sd("latency_arb", **kw),
                )
            elif not strategy_enabled("latency_arb"):
                sd(
                    "latency_arb",
                    market_id=market.get("condition_id") or "",
                    question=question[:500],
                    decision="SKIP",
                    reason="latency_arb disabled in runtime_config",
                )
                kraken_arb_result = None
            else:
                kraken_arb_result = None
            if kraken_arb_result:
                log.info(f"LATENCY ARB: {kraken_arb_result['recommendation']} | edge={kraken_arb_result['edge']:.3f} | {kraken_arb_result['reasoning']}")
                k_analysis = {
                    "recommendation": kraken_arb_result["recommendation"],
                    "edge": kraken_arb_result["edge"],
                    "confidence": kraken_arb_result["confidence"],
                    "reasoning": kraken_arb_result["reasoning"],
                    "probability": min(0.95, max(0.05, 0.5 + float(kraken_arb_result["edge"]))),
                }
                stake_k = compute_kelly_stake(
                    k_analysis,
                    market,
                    bankroll_state,
                    kelly_mult=er_scan["kelly_fraction"],
                    max_single_usd=er_scan["max_single_position_usd"],
                )
                if stake_k < MIN_BET_USD:
                    stake_k = min(
                        MIN_BET_USD,
                        bankroll_state.get("available", 0),
                        er_scan["max_single_position_usd"],
                    )
                stake_k = min(stake_k, er_scan["max_single_position_usd"], bankroll_state.get("available", 0))
                poly_yes = float(kraken_arb_result.get("poly_yes_price") or 0.5)
                p = float(k_analysis["probability"])
                if kraken_arb_result["recommendation"] == "BUY_YES":
                    ev_pd = (p - poly_yes) / max(poly_yes, 1e-6)
                else:
                    no_p = 1.0 - poly_yes
                    ev_pd = ((1.0 - p) - no_p) / max(no_p, 1e-6)
                summary["signals"].append(
                    {
                        "question": question[:80],
                        "signal": kraken_arb_result["recommendation"],
                        "edge_pct": round(kraken_arb_result["edge"] * 100, 2),
                        "confidence": kraken_arb_result["confidence"],
                        "strategy": "latency_arb",
                        "reasoning": kraken_arb_result["reasoning"],
                        "market_pct": round(poly_yes * 100, 2),
                        "market_price": poly_yes,
                        "ev_per_dollar": round(ev_pd, 4),
                        "bet_usd": round(stake_k, 2),
                        "kraken_move_usd": kraken_arb_result.get("kraken_move_usd"),
                        "kraken_move_pct": kraken_arb_result.get("kraken_move_pct"),
                    }
                )
                if (
                    not trade_halted
                    and latency_arb_placed_this_scan < ARB_MAX_TRADES_PER_SCAN
                ):
                    trade_result = place_trade(
                        poly,
                        market,
                        k_analysis,
                        float(stake_k),
                        strategy="latency_arb",
                    )
                    if trade_result:
                        trades_placed += 1
                        latency_arb_placed_this_scan += 1
                        bankroll_state["available"] = max(bankroll_state.get("available", 0) - stake_k, 0)
                        bankroll_state["exposure"] = bankroll_state.get("exposure", 0) + stake_k
                        sd(
                            "latency_arb",
                            market_id=market.get("condition_id") or "",
                            question=question[:500],
                            decision="TRADE",
                            reason=f"{kraken_arb_result['recommendation']} placed ${float(stake_k):.2f}",
                            edge=float(kraken_arb_result["edge"]),
                            market_prob=poly_yes,
                            bet_size=float(stake_k),
                        )
                    else:
                        sd(
                            "latency_arb",
                            market_id=market.get("condition_id") or "",
                            question=question[:500],
                            decision="SKIP",
                            reason="place_trade returned no fill / blocked (risk or CLOB)",
                            edge=float(kraken_arb_result["edge"]),
                            market_prob=poly_yes,
                            bet_size=float(stake_k),
                        )
                elif trade_halted:
                    sd(
                        "latency_arb",
                        market_id=market.get("condition_id") or "",
                        question=question[:500],
                        decision="SKIP",
                        reason="trade halted: " + ",".join(halt_reasons),
                        edge=float(kraken_arb_result["edge"]),
                        market_prob=poly_yes,
                        bet_size=float(stake_k),
                    )
                elif latency_arb_placed_this_scan >= ARB_MAX_TRADES_PER_SCAN:
                    log.info(
                        "LATENCY ARB: skip trade (per-scan cap %s reached) | %s",
                        ARB_MAX_TRADES_PER_SCAN,
                        question[:50],
                    )
                    sd(
                        "latency_arb",
                        market_id=market.get("condition_id") or "",
                        question=question[:500],
                        decision="SKIP",
                        reason=f"per-scan trade cap {ARB_MAX_TRADES_PER_SCAN} reached",
                        edge=float(kraken_arb_result["edge"]),
                        market_prob=poly_yes,
                        bet_size=float(stake_k),
                    )
                continue  # Skip Claude for this market
    
            # 3. Claude directional — disabled (weather, plugin scanners, pure/latency arb cover trading).
            continue

        summary["trades_placed"] = trades_placed
        log.info(f"─── Scan complete. Trades placed: {trades_placed} ───")
    
        # Persist status.json for external monitors
        # Trial day calculation
        trial_start = datetime(2026, 3, 19, tzinfo=timezone.utc)
        trial_day = (datetime.now(timezone.utc) - trial_start).days + 1
    
        # Strategy breakdown (raw list); status "signals" collapsed for duplicate Kraken rows
        raw_signals = summary.get("signals", [])
        all_signals = _collapse_latency_arb_signals(raw_signals)
        weather_sigs = [s for s in raw_signals if s.get("strategy") == "weather_noaa"]
        kraken_sigs = [s for s in raw_signals if s.get("strategy") == "latency_arb"]
        crypto_sigs  = [s for s in all_signals if s.get("strategy") == "crypto_scanner"]
        politics_sigs = [s for s in all_signals if s.get("strategy") == "politics_scanner"]
        arb_sigs     = summary.get("arb", [])
    
        # Top 3 weather signals by edge
        top_weather = sorted(
            [s for s in weather_sigs if s.get("edge_pct", 0) > 0],
            key=lambda x: x.get("edge_pct", 0), reverse=True
        )[:15]
    
        h_full, r_full = new_trades_blocked(
            trading_paused_env=TRADING_PAUSED, drawdown_halt=drawdown_halt
        )
        r_status = list(r_full)
        if _daily_loss_cap_breached():
            r_status.append("max_daily_loss_usd")
        h_status = len(r_status) > 0

        status_payload = {
            "last_scan": summary["ts"],
            "btc_price": summary.get("btc_price"),
            "markets_analyzed": summary.get("markets_scanned", 0),
            "trades_placed": trades_placed,
            "pnl_24h": memory.get_pnl_24h(),
            "reconcile_warnings": summary.get("reconcile_warnings", []),
            "resolved_live": summary.get("resolved_live", []),
            "bot_status": "OK" if not summary.get("errors") else "ERROR",
            "last_signals": summary.get("notable", [])[:5],
            "signals": all_signals,
            "arb": arb_sigs[-10:],
            "arb_checks": summary.get("arb_checks", [])[-10:],
            # New trial + strategy fields
            "trial_day": min(trial_day, 7),
            "trial_bankroll": memory.get_paper_bankroll() if hasattr(memory, "get_paper_bankroll") else 1000.0,
            "trial_pnl_total": memory.get_pnl_since(trial_start) if hasattr(memory, "get_pnl_since") else 0.0,
            "strategy_breakdown": {
                "weather_signals": len(weather_sigs),
                "kraken_signals": len(kraken_sigs),
                "arb_signals": len(arb_sigs),
                "crypto_signals": len(crypto_sigs),
                "politics_signals": len(politics_sigs),
            },
            "top_weather_signals": top_weather,
            "open_positions": [
                {**t, "current_price": None, "unrealized_pnl": 0.0}
                for t in memory.get_all_open_trades()
            ],
            "closed_positions": memory.get_closed_trades(limit=20),
            "control": {
                **control_status_summary(),
                "env_trading_paused": TRADING_PAUSED,
                "drawdown_pause": drawdown_halt,
                "new_trades_blocked": h_status,
                "block_reasons": r_status,
                "effective_risk": {
                    "min_edge": er_scan["min_edge"],
                    "kelly_fraction": er_scan["kelly_fraction"],
                    "max_single_position_usd": er_scan["max_single_position_usd"],
                    "paper_bankroll": er_scan["paper_bankroll"],
                    "daily_drawdown_limit_pct": er_scan["daily_drawdown_limit_pct"],
                },
            },
        }
        try:
            with open(_status_json_path(), "w") as f:
                json.dump(status_payload, f, indent=2)
        except Exception as e:
            log.warning(f"Failed to write status.json: {e}")
    
        # 7. Fire orchestrator event only if something notable happened
        if summary["notable"] or summary["errors"]:
            pnl_24h = status_payload["pnl_24h"]
            summary["pnl_24h"] = pnl_24h
    
            trades_msg = f"{trades_placed} trade(s) placed" if trades_placed else "no trades"
            signals_msg = f"{len(summary['notable'])} signal(s)" if summary["notable"] else ""
            parts = [x for x in [trades_msg if trades_placed else None, signals_msg] if x]
            event_text = f"📊 Scan complete — {', '.join(parts) or 'notable activity'} | PnL 24h: ${pnl_24h:+.2f}"
            emit_event(event_text, summary)
    
        # 8. Win rate check — may trigger Codex (Agent 2) if below threshold
        wr_result = check_and_maybe_improve()
        if wr_result.get("codex_triggered"):
            summary["codex_triggered"] = True
            summary["codex_reason"] = wr_result.get("reason", "")
            emit_event(
                f"🤖 Codex triggered: {wr_result['reason']} | Win rate: {wr_result['win_rate']:.1%}",
                summary,
            )

    finally:
        _release_scan_lock(lock_f)

# ─────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────
SCAN_INTERVAL_SEC = int(os.environ.get("SCAN_INTERVAL_SEC", "300"))

if __name__ == "__main__":
    log.info("Scanner starting (loop interval=%ds, Kraken feed persistent)", SCAN_INTERVAL_SEC)
    while True:
        try:
            scan_and_trade()
        except Exception as e:
            log.error("scan_and_trade crashed: %s", e, exc_info=True)
        log.info("Next scan in %ds…", SCAN_INTERVAL_SEC)
        time.sleep(SCAN_INTERVAL_SEC)
