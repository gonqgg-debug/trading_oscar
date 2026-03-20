"""
market_scanner.py
OpenClaw skill — corre cada 5 minutos via cron
Conecta Polymarket + Claude + ejecución de trades
"""

import json
from kraken_arb import start_kraken_feed, run_latency_arb_scan
import os
import subprocess
import time
import logging
from datetime import datetime, timezone

import requests
from anthropic import Anthropic
from py_clob_client import ClobClient
from py_clob_client.clob_types import OrderArgs, OrderType

from memory import TradeMemory
from helpers import get_btc_spot, get_btc_delta, get_btc_momentum, get_btc_oracle, fetch_news_summary, send_telegram
from win_rate_check import check_and_maybe_improve
from market_cache import load_markets, refresh_cache


start_kraken_feed()

# Current Strategy Stack:
# 1. Weather NOAA (PRIMARY): Edges of 10-67% found consistently across 6 cities, 3 days ahead.
# 2. Kraken Latency Arb (SECONDARY): Executes mechanically when BTC moves >$50 in 30 seconds.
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
ENABLE_BAYES_UPDATE = os.environ.get("ENABLE_BAYES_UPDATE", "true").lower() == "true"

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
MAX_DAILY_SPEND     = float(os.environ.get("MAX_DAILY_SPEND", "100.0"))
MIN_VOLUME_USD      = float(os.environ.get("MIN_VOLUME_USD", "50000"))
MIN_BET_USD         = float(os.environ.get("MIN_BET_USD", "2.0"))
TAKE_PROFIT_PCT     = float(os.environ.get("TAKE_PROFIT_PCT", "0.20"))
STOP_LOSS_PCT       = float(os.environ.get("STOP_LOSS_PCT", "0.10"))
TIME_STOP_HOURS     = float(os.environ.get("TIME_STOP_HOURS", "24"))

ARB_SUM_THRESHOLD   = float(os.environ.get("ARB_SUM_THRESHOLD", "0.985"))
MAX_ARB_USD         = float(os.environ.get("MAX_ARB_USD", "25.0"))
ARB_PRIMARY         = os.environ.get("ARB_PRIMARY", "true").lower() == "true"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("market_scanner")

# ─────────────────────────────────────────
# INIT CLIENTES
# ─────────────────────────────────────────
claude = Anthropic(api_key=ANTHROPIC_API_KEY)
memory = TradeMemory()

def get_bankroll_state(poly: ClobClient) -> dict:
    """Returns total bankroll, available cash, and exposure."""
    if PAPER_TRADING:
        budget = memory.get_budget_state(PAPER_BANKROLL, MAX_OPEN_POSITIONS, MAX_DAILY_SPEND)
        total = PAPER_BANKROLL
        exposure = total - budget["bankroll_remaining"]
        available = budget["bankroll_remaining"]
        return {"total": total, "available": available, "exposure": exposure, "budget": budget}
    try:
        balances = poly.get_balances()
        usdc = float(balances.get("USDC", 0) or balances.get("USDC.e", 0) or balances.get("USDC.E", 0) or 0)
    except Exception as e:
        log.warning(f"Failed to fetch balances: {e}")
        usdc = 0.0
    return {"total": usdc, "available": usdc, "exposure": 0.0, "budget": None}


def compute_kelly_stake(analysis: dict, market: dict, bankroll_state: dict) -> float:
    recommendation = analysis["recommendation"]
    if recommendation == "HOLD":
        return 0.0
    token_index = 0 if recommendation == "BUY_YES" else 1
    price = float(market["tokens"][token_index]["price"] or 0)
    if price <= 0 or price >= 1:
        return 0.0
    implied_prob = price
    model_prob = analysis.get("probability", 0.5)
    if recommendation == "BUY_NO":
        model_prob = 1 - model_prob
        implied_prob = price
    odds = (1 / max(price, 1e-6)) - 1
    if odds <= 0:
        return 0.0
    kelly = (model_prob * odds - (1 - model_prob)) / odds
    if kelly <= 0:
        return 0.0
    fraction = kelly / 4  # quarter Kelly
    total = bankroll_state.get("total", 0)
    available = bankroll_state.get("available", 0)
    max_allocation = total * 0.7
    exposure = bankroll_state.get("exposure", 0)
    room = max(max_allocation - exposure, 0)
    stake = min(fraction * total, available, room)
    return max(stake, 0)

def get_poly_client() -> ClobClient:
    """Inicializa ClobClient con autenticación Level 2 (API key + wallet)."""
    client = ClobClient(
        host=POLY_HOST,
        chain_id=137,                    # Polygon mainnet
        key=POLY_PRIVATE_KEY,
        signature_type=2,                # EOA (Externally Owned Account)
        funder=os.environ.get("POLY_FUNDER_ADDRESS"),  # opcional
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



def bayes_update_probability(prior: float, question: str, news_summary: str):
    """
    Bayesian update: posterior = (likelihood * prior) / evidence
    likelihood approximates P(news | YES), evidence approximates P(news).
    We estimate likelihood/evidence via Claude using the Exa news summary.
    """
    if not ENABLE_BAYES_UPDATE:
        return prior, None
    if not news_summary or news_summary.strip().lower().startswith('no recent news'):
        return prior, None

    prompt = {
        "question": question,
        "prior": prior,
        "news_summary": news_summary,
        "task": (
            "Estimate two numbers in [0,1]: "
            "likelihood = P(news | YES) and evidence = P(news). "
            "Return STRICT JSON: {\"likelihood\": x, \"evidence\": y}. "
            "Be conservative; if news is weak/irrelevant set likelihood≈evidence."
        ),
    }
    try:
        resp = claude.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=200,
            system="You are a careful quantitative analyst. Output only JSON.",
            messages=[{"role": "user", "content": json.dumps(prompt)}],
        )
        raw = resp.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        import re as _re
        raw = _re.sub(r",\s*([}\]])", r"\1", raw)
        j = json.loads(raw)
        likelihood = float(j.get("likelihood"))
        evidence = float(j.get("evidence"))
        # sanitize
        likelihood = max(0.0, min(1.0, likelihood))
        evidence = max(1e-6, min(1.0, evidence))
        posterior = (likelihood * prior) / evidence
        posterior = max(0.0, min(1.0, posterior))
        return posterior, {"likelihood": likelihood, "evidence": evidence}
    except Exception as e:
        log.debug(f"Bayes update skipped: {e}")
        return prior, None

# ─────────────────────────────────────────
# CORE: ejecutar trade
# ─────────────────────────────────────────
def place_trade(poly: ClobClient, market: dict, analysis: dict, stake_usd: float) -> dict | None:
    """
    Coloca una orden en Polymarket (real o paper según PAPER_TRADING).
    stake_usd es el tamaño nominal en USD.
    """
    recommendation = analysis["recommendation"]
    if recommendation == "HOLD" or stake_usd <= 0:
        return None

    token_index = 0 if recommendation == "BUY_YES" else 1
    price       = float(market["tokens"][token_index]["price"])
    size        = round(stake_usd / max(price, 0.0001), 2)

    # ── PAPER TRADING MODE ──────────────────────────────────────
    if PAPER_TRADING:
        paper_id = f"PAPER-{int(time.time())}"
        log.info(f"[PAPER] {recommendation} {market['question'][:40]} @ {price:.4f} × {size} shares (${stake_usd:.2f})")
        memory.log_trade(
            question=market.get("question", ""),
            side=recommendation,
            entry_price=price,
            size_usd=stake_usd,
            order_id=paper_id,
            paper=True,
            condition_id=market.get("condition_id", ""),
        )
        return {"paper": True, "order_id": paper_id, "price": price, "size": size}

    # ── LIVE TRADING ─────────────────────────────────────────────
    token_id = market["tokens"][token_index]["token_id"]
    order_args = OrderArgs(
        token_id=token_id,
        price=price,
        size=size,
        side="BUY",
    )
    try:
        signed_order = poly.create_order(order_args)
        result = poly.post_order(signed_order, OrderType.GTC)
        log.info(f"Order placed: {recommendation} {market['question'][:40]} @ {price:.4f} × {size}")
        memory.log_trade(
            question=market.get("question", ""),
            side=recommendation,
            entry_price=price,
            size_usd=stake_usd,
            order_id=result.get("orderID", "unknown"),
            paper=True,
            condition_id=market.get("condition_id", ""),
        )
        return result
    except Exception as e:
        log.error(f"Order failed: {e}")
        return None



def _get_current_token_price(condition_id: str, side: str) -> float | None:
    """Fetch current token price for an open position."""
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


def check_and_close_positions(poly: ClobClient) -> list[dict]:
    """Paper-mode auto-exit: TP/SL for all; time-stop for non-micro markets."""
    closed = []
    if not PAPER_TRADING:
        return closed

    now = datetime.now(timezone.utc)
    for t in memory.get_all_open_trades():
        try:
            side = (t.get("side") or "").upper()
            entry = float(t.get("entry_price") or 0)
            size_usd = float(t.get("size_usd") or 0)
            cid = t.get("condition_id") or ""
            if entry <= 0 or size_usd <= 0 or not cid:
                continue

            curr = _get_current_token_price(cid, side)
            if curr is None or curr <= 0:
                continue

            shares = size_usd / entry
            value = shares * curr
            pnl = value - size_usd
            pnl_pct = pnl / size_usd

            # age
            ts = datetime.fromisoformat((t.get("ts") or '').replace('Z', '+00:00'))
            age_h = (now - ts).total_seconds() / 3600

            should_close = False
            reason = ''
            if pnl_pct >= TAKE_PROFIT_PCT:
                should_close = True
                reason = f"TP {pnl_pct:.0%}"
            elif pnl_pct <= -STOP_LOSS_PCT:
                should_close = True
                reason = f"SL {pnl_pct:.0%}"
            elif age_h >= TIME_STOP_HOURS:
                should_close = True
                reason = f"TIME {age_h:.1f}h"

            if should_close:
                memory.resolve_trade(t.get('order_id'), outcome='CLOSED', pnl_usd=round(pnl,2), exit_price=curr)
                closed.append({"order_id": t.get('order_id'), "pnl_usd": round(pnl,2), "pnl_pct": round(pnl_pct,4), "reason": reason})
        except Exception:
            continue

    return closed



def try_arb_trade(poly: ClobClient, market: dict, bankroll_state: dict) -> dict | None:
    """
    Pure arbitrage: if YES+NO < threshold, buy both sides for risk-free payoff (ignoring execution risk).
    Returns a summary dict if opportunity exists (executed or not).
    """
    try:
        tokens = market.get('tokens', [])
        if len(tokens) < 2:
            return None
        yes_p = float(tokens[0].get('price') or 0)
        no_p  = float(tokens[1].get('price') or 0)
        if yes_p <= 0 or no_p <= 0:
            return None
        s = yes_p + no_p
        if s >= ARB_SUM_THRESHOLD:
            return None

        edge = 1.0 - s
        # capacity under bankroll rules
        total = bankroll_state.get('total', 0.0)
        exposure = bankroll_state.get('exposure', 0.0)
        room = max((total * 0.7) - exposure, 0.0)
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
            return info

        # Buy equal shares of YES and NO by splitting stake proportional to price
        stake_yes = stake_total * (yes_p / s)
        stake_no  = stake_total * (no_p / s)

        a_yes = {'recommendation': 'BUY_YES'}
        a_no  = {'recommendation': 'BUY_NO'}
        r1 = place_trade(poly, market, a_yes, stake_yes)
        r2 = place_trade(poly, market, a_no, stake_no)
        if r1 and r2:
            info['executed'] = True
            bankroll_state['available'] = max(bankroll_state.get('available',0)-stake_total, 0)
            bankroll_state['exposure'] = bankroll_state.get('exposure',0) + stake_total
        return info
    except Exception:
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

# ─────────────────────────────────────────
# MAIN SCAN LOOP
# ─────────────────────────────────────────
def scan_and_trade():
    """
    Función principal. OpenClaw la llama cada 5 minutos via cron.
    Oscar (orchestrator) receives events and decides what to relay to Telegram.
    Claude (via analyze_market) is the strategist — does all market analysis.
    This function does NOT send Telegram messages directly.
    """
    log.info("─── Starting market scan ───")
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

    try:
        poly = get_poly_client()
    except Exception as e:
        err = f"Polymarket client init failed: {e}"
        log.error(err)
        summary["errors"].append(err)
        emit_event(f"🚨 Bot error: {err}", summary)
        return


    # 0. Resolve paper weather trades — DISABLED (let markets resolve naturally via Gamma API)
    # Resolver removed — positions stay open until market expiry
        open_trades = memory.get_all_open_trades()
        now_ts = time.time()
        for trade in open_trades:
            cid = trade.get("condition_id")
            if not cid:
                continue
            entry_price = trade.get("entry_price", 0.5)
            size_usd = trade.get("size_usd", 0)
            trade_ts = trade.get("ts", now_ts)
            # Parse timestamp
            try:
                import datetime as dt
                trade_time = dt.datetime.fromisoformat(trade_ts).timestamp() if isinstance(trade_ts, str) else float(trade_ts)
            except Exception:
                trade_time = now_ts - 3600
            hours_open = (now_ts - trade_time) / 3600

            try:
                mkt_data = poly.get_market(cid)
                tokens = mkt_data.get("tokens", [])
                current_price = float(tokens[0].get("price", entry_price)) if tokens else entry_price
            except Exception:
                current_price = entry_price

            # Resolve conditions
            should_resolve = False
            outcome = "open"
            exit_price = current_price

            if current_price >= 0.90:
                should_resolve = True
                outcome = "win"
                exit_price = 1.0
                pnl = size_usd * (1.0 - entry_price) / entry_price
            elif current_price <= 0.05 and hours_open >= 2:
                should_resolve = True
                outcome = "loss"
                exit_price = 0.0
                pnl = -size_usd
            elif hours_open >= 25:
                should_resolve = True
                outcome = "win" if current_price > entry_price else "loss"
                pnl = size_usd * (current_price - entry_price) / entry_price

            if should_resolve:
                memory.resolve_trade(trade["order_id"], outcome, pnl, exit_price)
                log.info(f"PAPER RESOLVED: {outcome} | PnL=${pnl:.2f} | {trade.get('question','')[:50]}")
    except Exception as e:
        log.warning(f"Paper resolver error: {e}")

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

    # ── Strategy 3: Weather NOAA ─────────────────────────────────────────
    try:
        from weather_scanner import scan_weather_markets, check_weather_exits, format_weather_signal
        available_bankroll = bankroll_state.get("available", 1000.0)

        # Fetch weather markets separately (different category from BTC)
        try:
            weather_raw = poly.get_markets(next_cursor="MA==")
            weather_all = weather_raw.get("data", [])
            # Filter to weather/temperature markets
            weather_markets = [
                m for m in weather_all
                if any(kw in m.get("question", "").lower()
                       for kw in ["temperature", "fahrenheit", "highest temp", "low temp"])
                and m.get("accepting_orders", False)
            ]
            log.info(f"Weather markets found: {len(weather_markets)}")
        except Exception as e:
            log.warning(f"Weather market fetch failed: {e}")
            weather_markets = []

        # Try advanced scanner first (NOAA daily + Claude buckets)
        try:
            from weather_scanner import scan_weather_markets_advanced
            weather_signals_adv = scan_weather_markets_advanced(poly, claude, available_bankroll)
            if weather_signals_adv:
                weather_signals = weather_signals_adv
            else:
                weather_signals = scan_weather_markets(weather_markets, available_bankroll)
        except Exception as we:
            log.warning(f"Advanced weather scan failed: {we}")
            weather_signals = scan_weather_markets(weather_markets, available_bankroll)
        for ws in weather_signals:
                log.info(f"WEATHER SIGNAL: {ws.direction} | edge={ws.edge:.3f} | {ws.market_question[:50]}")
                summary["signals"].append({
                    "question": ws.market_question[:80],
                    "signal": ws.direction,
                    "edge_pct": round(ws.edge * 100, 2),
                    "confidence": ws.noaa_prob,
                    "ev_per_dollar": ws.ev_per_dollar,
                    "bet_usd": ws.bet_size,
                    "strategy": "weather_noaa",
                    "reasoning": ws.reason,
                })
                # Skip if already have open position in this market
                open_cids = [t.get("condition_id") for t in memory.get_all_open_trades()]
                if ws.market_id in open_cids:
                    log.info(f"SKIP duplicate position: {ws.market_question[:50]}")
                    continue

                if not TRADING_PAUSED:
                    # Build market dict from condition_id for paper trade
                    mkt = {
                        "condition_id": ws.market_id,
                        "question": ws.market_question,
                        "tokens": [{"token_id": ws.market_id, "price": ws.market_price}],
                    }
                    trade_result = place_trade(poly, mkt, {
                        "recommendation": ws.direction,
                        "edge": ws.edge,
                        "confidence": ws.noaa_prob,
                        "reasoning": ws.reason,
                        "probability": ws.noaa_prob,
                    }, float(ws.bet_size))
                    if trade_result:
                        trades_placed += 1
                        log.info(f"WEATHER PAPER TRADE: {ws.direction} ${ws.bet_size:.2f} | {ws.market_question[:50]}")

        # Check exits for open weather positions
        open_positions = memory.get_all_open_trades()
        weather_exits = check_weather_exits(open_positions, poly)
        for exit_pos in weather_exits:
            log.info(f"WEATHER EXIT: {exit_pos['reason']}")
            # TODO: place sell order when Polymarket supports it

    except Exception as e:
        log.warning(f"Weather scan error: {e}")
    # ── End Weather ───────────────────────────────────────────────────────────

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
        arb = try_arb_trade(poly, market, bankroll_state)
        if arb:
            summary["arb"].append(arb)
            if arb.get("executed"):
                trades_placed += 2
            # Arb is Strategy 1 (primary). Skip directional analysis for this market.
            if ARB_PRIMARY:
                continue

        # 2.6 Strategy 2: Kraken latency arb (primary directional)
        from kraken_arb import check_latency_arb, get_kraken_signal
        kraken_arb_result = check_latency_arb(market)
        if kraken_arb_result:
            log.info(f"LATENCY ARB: {kraken_arb_result['recommendation']} | edge={kraken_arb_result['edge']:.3f} | {kraken_arb_result['reasoning']}")
            summary["signals"].append({
                "question": question[:80],
                "signal": kraken_arb_result["recommendation"],
                "edge_pct": round(kraken_arb_result["edge"] * 100, 2),
                "confidence": kraken_arb_result["confidence"],
                "strategy": "latency_arb",
                "reasoning": kraken_arb_result["reasoning"],
            })
            # Execute if not paused
            if not TRADING_PAUSED:
                trade_result = place_trade(poly, market, {
                    "recommendation": kraken_arb_result["recommendation"],
                    "edge": kraken_arb_result["edge"],
                    "confidence": kraken_arb_result["confidence"],
                    "reasoning": kraken_arb_result["reasoning"],
                    "probability": 0.5 + kraken_arb_result["edge"],
                }, bankroll_state)
                if trade_result:
                    trades_placed += 1
            continue  # Skip Claude for this market

        # 3. Claude directional — DISABLED
        continue  # skip directional analysis for BTC micro markets
        # analysis = analyze_market(market, btc_price, btc_delta, btc_oracle)
        analysis = None
        if analysis is None:
            continue

        edge       = analysis.get("edge", 0)
        confidence = analysis.get("confidence", 0)
        rec        = analysis.get("recommendation", "HOLD")

        log.info(f"  edge={edge:.2f} conf={confidence:.2f} → {rec}")


        # 4. Trade decision: edge > MIN_EDGE AND confidence > MIN_CONFIDENCE
        should_trade = (
            abs(edge) > MIN_EDGE
            and confidence > MIN_CONFIDENCE
            and rec != "HOLD"
        )
        stake_usd = compute_kelly_stake(analysis, market, bankroll_state)
        # min-bet floor for small-but-valid edges (still respects bankroll cap)
        if abs(edge) > MIN_EDGE and rec != "HOLD" and stake_usd > 0 and stake_usd < MIN_BET_USD:
            stake_usd = min(MIN_BET_USD, bankroll_state.get("available", 0), max((bankroll_state.get("total", 0)*0.7) - bankroll_state.get("exposure", 0), 0))

        if stake_usd <= 0:
            should_trade = False
        # Dashboard signal capture (after sizing)
        try:
            yes_p = float(market["tokens"][0]["price"])
            no_p = float(market["tokens"][1]["price"])
            model_p_yes = float(analysis.get("probability", 0.5))
            if rec == "BUY_YES":
                market_p = yes_p
                claude_p = model_p_yes
                ev_per_dollar = (claude_p - market_p) / max(market_p, 1e-6)
            elif rec == "BUY_NO":
                market_p = no_p
                claude_p = 1 - model_p_yes
                ev_per_dollar = (claude_p - market_p) / max(market_p, 1e-6)
            else:
                market_p = yes_p
                claude_p = model_p_yes
                ev_per_dollar = (claude_p - market_p) / max(market_p, 1e-6)
            kelly_q = stake_usd / max(bankroll_state.get("total", 1.0), 1e-6)
            summary["signals"].append({
                "question": question,
                "market_pct": round(market_p * 100, 2),
                "claude_pct": round(claude_p * 100, 2),
                "edge_pct": round((claude_p - market_p) * 100, 2),
                "ev_per_dollar": round(ev_per_dollar, 4),
                "kelly_quarter_pct": round(kelly_q * 100, 3),
                "bet_usd": round(stake_usd, 2),
                "signal": rec.replace("_", " "),
            })
            # Exact scan output template (for logs/telemetry)
            try:
                sig_txt = ("BUY YES" if rec=="BUY_YES" else "BUY NO" if rec=="BUY_NO" else "SKIP")
                market_pct = round(market_p*100, 2)
                claude_pct = round(claude_p*100, 2)
                edge_pct = round((claude_p-market_p)*100, 2)
                evd = (ev_per_dollar if ev_per_dollar is not None else 0.0)
                kellyq_pct = round((stake_usd / max(bankroll_state.get("total", 1.0), 1e-6))*100, 3)
                block = (
                    f"Market: {question}\\n"
                    f"Market: {market_pct:.2f}% | Claude: {claude_pct:.2f}% | Edge: {edge_pct:+.2f}%\\n"
                    f"EV/dollar: ${evd:+.2f}\\n"
                    f"Kelly(¼): {kellyq_pct:.3f}% → Bet: ${stake_usd:.2f}\\n"
                    f"Signal: {sig_txt}"
                )
                print(block)
            except Exception:
                pass
        except Exception:
            pass


        order_result = None
        if should_trade and (not TRADING_PAUSED):
            order_result = place_trade(poly, market, analysis, stake_usd)
            if order_result:
                trades_placed += 1
                bankroll_state["available"] = max(bankroll_state.get("available", 0) - stake_usd, 0)
                bankroll_state["exposure"] = bankroll_state.get("exposure", 0) + stake_usd

        # 5. Log to memory DB
        memory.log_scan(
            question=question,
            analysis=analysis,
            traded=order_result is not None,
            market_data=market,
        )

        # 6. Collect notable signals for Oscar to report
        is_notable = order_result is not None or abs(edge) > 0.15
        if is_notable:
            yes_p = float(market["tokens"][0]["price"])
            summary["notable"].append({
                "question": question[:80],
                "edge": round(edge, 3),
                "confidence": round(confidence, 2),
                "recommendation": rec,
                "yes_price": round(yes_p, 3),
                "traded": order_result is not None,
            })

        time.sleep(1.5)

    summary["trades_placed"] = trades_placed
    log.info(f"─── Scan complete. Trades placed: {trades_placed} ───")

    # Persist status.json for external monitors
    # Trial day calculation
    trial_start = datetime(2026, 3, 19, tzinfo=timezone.utc)
    trial_day = (datetime.now(timezone.utc) - trial_start).days + 1

    # Strategy breakdown
    all_signals = summary.get("signals", [])
    weather_sigs = [s for s in all_signals if s.get("strategy") == "weather_noaa"]
    kraken_sigs  = [s for s in all_signals if s.get("strategy") == "latency_arb"]
    arb_sigs     = summary.get("arb", [])

    # Top 3 weather signals by edge
    top_weather = sorted(
        [s for s in weather_sigs if s.get("edge_pct", 0) > 0],
        key=lambda x: x.get("edge_pct", 0), reverse=True
    )[:15]

    status_payload = {
        "last_scan": summary["ts"],
        "btc_price": summary.get("btc_price"),
        "markets_analyzed": summary.get("markets_scanned", 0),
        "trades_placed": trades_placed,
        "pnl_24h": memory.get_pnl_24h(),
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
        },
        "top_weather_signals": top_weather,
        "open_positions": [
            {**t, "current_price": None, "unrealized_pnl": 0.0}
            for t in memory.get_all_open_trades()
        ],
        "closed_positions": memory.get_closed_trades(limit=20),
    }
    try:
        with open("/root/polymarket_bot/status.json", "w") as f:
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

# ─────────────────────────────────────────
# ENTRY POINT (para correr manualmente)
# ─────────────────────────────────────────
if __name__ == "__main__":
    scan_and_trade()
