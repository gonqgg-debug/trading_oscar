import json, time, threading, logging
from collections import deque
import websocket, os

log = logging.getLogger("kraken_arb")

# Minimum absolute USD move in the window (noise filter).
MIN_MOVE_USD = float(os.environ.get("ARB_MIN_MOVE_USD", "400"))
# Minimum move as percentage of price, e.g. 0.12 means 0.12% (both USD and pct gates must pass).
MIN_MOVE_PCT = float(os.environ.get("ARB_MIN_MOVE_PCT", "0.12"))
MIN_EDGE_POLY = float(os.environ.get("ARB_MIN_EDGE", "0.06"))
WINDOW_SECONDS = int(os.environ.get("ARB_WINDOW_SEC", "30"))
MAX_OPEN_POSITIONS = int(os.environ.get("ARB_MAX_POSITIONS", "3"))
# Maps BTC return in window (fraction) → implied shift in YES probability; tune via env.
PROB_SHIFT_MULT = float(os.environ.get("ARB_PROB_SHIFT_MULT", "15"))
# Reject signals if the latest Kraken tick is older than this (seconds).
STALE_TICK_MAX_AGE = float(os.environ.get("ARB_STALE_TICK_SEC", "10"))
# Max latency_arb entries placed per scanner loop (see market_scanner).
ARB_MAX_TRADES_PER_SCAN = int(os.environ.get("ARB_MAX_TRADES_PER_SCAN", "2"))

_btc_prices = deque(maxlen=60)
_btc_lock = threading.Lock()
_ws_running = False
_ws_thread_should_run = False


def _on_message(ws, msg):
    try:
        d = json.loads(msg)
        if isinstance(d, list) and len(d) > 1:
            trade = d[1]
            if isinstance(trade, list) and trade:
                price = float(trade[0][0])
                with _btc_lock:
                    _btc_prices.append({"price": price, "ts": time.time()})
    except Exception:
        pass


def _on_open(ws):
    ws.send(json.dumps({"event": "subscribe", "pair": ["XBT/USD"], "subscription": {"name": "trade"}}))
    log.info("Kraken WebSocket connected")


def _on_error(ws, err):
    log.warning(f"Kraken WS error: {err}")


def _on_close(ws, *args):
    # Do not clear _ws_thread_should_run — outer loop reconnects. Only log.
    log.info("Kraken WebSocket closed; reconnecting if feed thread is active")


def start_kraken_feed():
    global _ws_running, _ws_thread_should_run
    if _ws_thread_should_run:
        return
    _ws_thread_should_run = True
    _ws_running = True

    def run():
        global _ws_running
        while _ws_thread_should_run:
            try:
                ws = websocket.WebSocketApp(
                    "wss://ws.kraken.com",
                    on_message=_on_message,
                    on_open=_on_open,
                    on_error=_on_error,
                    on_close=_on_close,
                )
                ws.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as e:
                log.warning(f"Kraken WS restart: {e}")
            if _ws_thread_should_run:
                time.sleep(2)
        _ws_running = False

    threading.Thread(target=run, daemon=True).start()
    for _ in range(10):
        with _btc_lock:
            if _btc_prices:
                break
        time.sleep(1)
    log.info("Kraken feed ready")


def stop_kraken_feed():
    global _ws_thread_should_run, _ws_running
    _ws_thread_should_run = False
    _ws_running = False


def get_kraken_signal(window_seconds=WINDOW_SECONDS):
    now = time.time()
    with _btc_lock:
        recent = [p for p in _btc_prices if now - p["ts"] <= window_seconds]
        last_ts = _btc_prices[-1]["ts"] if _btc_prices else 0.0
    if len(recent) < 2:
        return {
            "signal": "NONE",
            "move_usd": 0.0,
            "move_pct": 0.0,
            "move_frac": 0.0,
            "current_price": 0.0,
            "ticks_in_window": 0,
            "stale": False,
        }
    if now - last_ts > STALE_TICK_MAX_AGE:
        log.debug(
            "Kraken signal suppressed: stale tick (age=%.1fs > %.1fs)",
            now - last_ts,
            STALE_TICK_MAX_AGE,
        )
        return {
            "signal": "NONE",
            "move_usd": 0.0,
            "move_pct": 0.0,
            "move_frac": 0.0,
            "current_price": recent[-1]["price"],
            "ticks_in_window": len(recent),
            "stale": True,
        }
    oldest = recent[0]["price"]
    current = recent[-1]["price"]
    if oldest <= 0:
        return {
            "signal": "NONE",
            "move_usd": 0.0,
            "move_pct": 0.0,
            "move_frac": 0.0,
            "current_price": current,
            "ticks_in_window": len(recent),
            "stale": False,
        }
    move_usd = current - oldest
    move_frac = abs(move_usd / oldest)
    move_pct = move_frac * 100.0
    pct_ok = move_pct >= MIN_MOVE_PCT
    usd_ok = abs(move_usd) >= MIN_MOVE_USD
    if not (usd_ok and pct_ok):
        signal = "NONE"
    elif move_usd > 0:
        signal = "UP"
    else:
        signal = "DOWN"
    return {
        "signal": signal,
        "move_usd": round(move_usd, 2),
        "move_pct": round(move_pct, 6),
        "move_frac": round(move_frac, 8),
        "current_price": current,
        "ticks_in_window": len(recent),
        "stale": False,
    }


def get_poly_implied_prob(market):
    try:
        return float(market["tokens"][0]["price"])
    except Exception:
        return 0.5


def _fair_yes_after_move(signal: str, move_frac: float) -> float:
    """Implied YES probability after a Kraken move; move_frac is |ΔP|/P (unitless)."""
    shift = move_frac * PROB_SHIFT_MULT
    if signal == "UP":
        return min(0.95, max(0.05, 0.5 + shift))
    if signal == "DOWN":
        return min(0.95, max(0.05, 0.5 - shift))
    return 0.5


def check_latency_arb(market, kraken: dict | None = None, *, log_decision=None):
    """
    If kraken is provided, reuse it (same snapshot for all markets in one scan).
    Edge uses move_frac = |Δprice|/price (not move_pct mistaken as probability).
    Optional log_decision(**kwargs) receives audit fields (strategy set by caller).
    """
    q = (market.get("question") or "")[:500]
    cid = market.get("condition_id") or ""

    def _log(decision: str, reason: str, **kw):
        if log_decision is None:
            return
        log_decision(
            question=q,
            market_id=cid,
            decision=decision,
            reason=reason,
            **kw,
        )

    kraken = kraken if kraken is not None else get_kraken_signal()
    poly_yes = get_poly_implied_prob(market)
    if kraken.get("signal") == "NONE" or kraken.get("stale"):
        rsn = "Kraken signal NONE" if kraken.get("signal") == "NONE" else "Kraken tick stale"
        _log(
            "SKIP",
            rsn,
            market_prob=poly_yes,
            meta={
                "move_usd": kraken.get("move_usd"),
                "move_pct": kraken.get("move_pct"),
                "stale": kraken.get("stale"),
                "ticks": kraken.get("ticks_in_window"),
            },
        )
        return None
    sig = kraken["signal"]
    move_frac = float(kraken.get("move_frac") or 0.0)
    fair_yes = _fair_yes_after_move(sig, move_frac)
    kraken_px = float(kraken.get("current_price") or 0)
    min_frac = MIN_MOVE_USD / max(kraken_px, 1000.0)
    relative_strength = min(1.0, move_frac / max(min_frac * 3.0, 1e-9))
    confidence = min(0.85, 0.55 + relative_strength * 0.30)

    if sig == "UP":
        edge = fair_yes - poly_yes
        if edge > MIN_EDGE_POLY:
            _log(
                "SIGNAL",
                f"BUY_YES edge={edge:.4f} > min {MIN_EDGE_POLY} | fair_yes={fair_yes:.3f} poly_yes={poly_yes:.3f}",
                edge=edge,
                model_prob=fair_yes,
                market_prob=poly_yes,
                meta={
                    "signal": sig,
                    "move_usd": kraken.get("move_usd"),
                    "move_pct": kraken.get("move_pct"),
                    "confidence": confidence,
                },
            )
            return {
                "recommendation": "BUY_YES",
                "edge": round(edge, 4),
                "confidence": confidence,
                "kraken_move_usd": kraken["move_usd"],
                "kraken_move_pct": kraken["move_pct"],
                "poly_yes_price": poly_yes,
                "reasoning": (
                    f"BTC +${kraken['move_usd']:.0f} ({kraken['move_pct']:.3f}%) in {WINDOW_SECONDS}s, "
                    f"fair_yes≈{fair_yes:.2f} vs Poly {poly_yes:.2%}"
                ),
            }
        _log(
            "SKIP",
            f"UP signal but edge {edge:.4f} <= MIN_EDGE_POLY {MIN_EDGE_POLY} (fair_yes={fair_yes:.3f} poly_yes={poly_yes:.3f})",
            edge=edge,
            model_prob=fair_yes,
            market_prob=poly_yes,
            meta={"signal": sig, "move_usd": kraken.get("move_usd"), "move_pct": kraken.get("move_pct")},
        )
    if sig == "DOWN":
        raw = poly_yes - fair_yes
        if raw > MIN_EDGE_POLY:
            edge_no = round(-raw, 4)
            _log(
                "SIGNAL",
                f"BUY_NO edge={edge_no:.4f} (raw {raw:.4f} > min {MIN_EDGE_POLY}) | fair_yes={fair_yes:.3f} poly_yes={poly_yes:.3f}",
                edge=edge_no,
                model_prob=fair_yes,
                market_prob=poly_yes,
                meta={
                    "signal": sig,
                    "move_usd": kraken.get("move_usd"),
                    "move_pct": kraken.get("move_pct"),
                    "confidence": confidence,
                },
            )
            return {
                "recommendation": "BUY_NO",
                "edge": edge_no,
                "confidence": confidence,
                "kraken_move_usd": kraken["move_usd"],
                "kraken_move_pct": kraken["move_pct"],
                "poly_yes_price": poly_yes,
                "reasoning": (
                    f"BTC ${kraken['move_usd']:.0f} ({kraken['move_pct']:.3f}%) in {WINDOW_SECONDS}s, "
                    f"fair_yes≈{fair_yes:.2f} vs Poly {poly_yes:.2%}"
                ),
            }
        _log(
            "SKIP",
            f"DOWN signal but edge insufficient: poly_yes-fair_yes={raw:.4f} <= MIN_EDGE_POLY {MIN_EDGE_POLY}",
            edge=-raw,
            model_prob=fair_yes,
            market_prob=poly_yes,
            meta={"signal": sig, "move_usd": kraken.get("move_usd"), "move_pct": kraken.get("move_pct")},
        )
    return None


def run_latency_arb_scan(markets, poly_client):
    if not _ws_thread_should_run:
        start_kraken_feed()
        time.sleep(3)
    kraken_signal = get_kraken_signal()
    log.info(
        f"Kraken: {kraken_signal['signal']} | move=${kraken_signal['move_usd']:+.0f} | "
        f"price=${kraken_signal['current_price']:,.0f}"
    )
    if kraken_signal["signal"] == "NONE":
        return []
    trades = []
    for market in markets[:MAX_OPEN_POSITIONS]:
        arb = check_latency_arb(market, kraken_signal)
        if arb:
            trades.append({**arb, "market": market, "strategy": "latency_arb"})
    return trades


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    start_kraken_feed()
    time.sleep(5)
    for i in range(6):
        sig = get_kraken_signal()
        print(
            f"[{i+1}] {sig['signal']} | ${sig['move_usd']:+.2f} ({sig['move_pct']:+.4f}%) | "
            f"${sig['current_price']:,.2f} | ticks={sig['ticks_in_window']}"
        )
        time.sleep(10)
    stop_kraken_feed()
