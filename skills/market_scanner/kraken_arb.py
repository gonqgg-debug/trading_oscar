import json, time, threading, logging
from collections import deque
import websocket, os

log = logging.getLogger("kraken_arb")

MIN_MOVE_USD = float(os.environ.get("ARB_MIN_MOVE_USD", "150"))
MIN_EDGE_POLY = float(os.environ.get("ARB_MIN_EDGE", "0.06"))
WINDOW_SECONDS = int(os.environ.get("ARB_WINDOW_SEC", "30"))
MAX_OPEN_POSITIONS = int(os.environ.get("ARB_MAX_POSITIONS", "3"))

_btc_prices = deque(maxlen=60)
_btc_lock = threading.Lock()
_ws_running = False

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
    global _ws_running
    _ws_running = False

def start_kraken_feed():
    global _ws_running
    if _ws_running:
        return
    _ws_running = True
    def run():
        while _ws_running:
            try:
                ws = websocket.WebSocketApp("wss://ws.kraken.com",
                    on_message=_on_message, on_open=_on_open,
                    on_error=_on_error, on_close=_on_close)
                ws.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as e:
                log.warning(f"Kraken WS restart: {e}")
            time.sleep(2)
    threading.Thread(target=run, daemon=True).start()
    for _ in range(10):
        with _btc_lock:
            if _btc_prices:
                break
        time.sleep(1)
    log.info("Kraken feed ready")

def stop_kraken_feed():
    global _ws_running
    _ws_running = False

def get_kraken_signal(window_seconds=WINDOW_SECONDS):
    now = time.time()
    with _btc_lock:
        recent = [p for p in _btc_prices if now - p["ts"] <= window_seconds]
    if len(recent) < 2:
        return {"signal": "NONE", "move_usd": 0.0, "move_pct": 0.0, "current_price": 0.0, "ticks_in_window": 0}
    oldest = recent[0]["price"]
    current = recent[-1]["price"]
    move_usd = current - oldest
    move_pct = (move_usd / oldest) * 100
    if abs(move_usd) < MIN_MOVE_USD:
        signal = "NONE"
    elif move_usd > 0:
        signal = "UP"
    else:
        signal = "DOWN"
    return {"signal": signal, "move_usd": round(move_usd, 2), "move_pct": round(move_pct, 4), "current_price": current, "ticks_in_window": len(recent)}

def get_poly_implied_prob(market):
    try:
        return float(market["tokens"][0]["price"])
    except Exception:
        return 0.5

def check_latency_arb(market):
    kraken = get_kraken_signal()
    poly_yes = get_poly_implied_prob(market)
    if kraken["signal"] == "NONE":
        return None
    if kraken["signal"] == "UP":
        edge = 0.5 + abs(kraken["move_pct"]) * 2 - poly_yes
        if edge > MIN_EDGE_POLY:
            return {"recommendation": "BUY_YES", "edge": round(edge, 4),
                    "confidence": min(0.85, 0.55 + abs(kraken["move_pct"]) * 5),
                    "kraken_move_usd": kraken["move_usd"], "poly_yes_price": poly_yes,
                    "reasoning": f"BTC +${kraken['move_usd']:.0f} in {WINDOW_SECONDS}s, Poly lags at {poly_yes:.2%}"}
    if kraken["signal"] == "DOWN":
        edge = poly_yes - (0.5 - abs(kraken["move_pct"]) * 2)
        if edge > MIN_EDGE_POLY:
            return {"recommendation": "BUY_NO", "edge": round(-edge, 4),
                    "confidence": min(0.85, 0.55 + abs(kraken["move_pct"]) * 5),
                    "kraken_move_usd": kraken["move_usd"], "poly_yes_price": poly_yes,
                    "reasoning": f"BTC -${abs(kraken['move_usd']):.0f} in {WINDOW_SECONDS}s, Poly lags at {poly_yes:.2%}"}
    return None

def run_latency_arb_scan(markets, poly_client):
    if not _ws_running:
        start_kraken_feed()
        time.sleep(3)
    kraken_signal = get_kraken_signal()
    log.info(f"Kraken: {kraken_signal['signal']} | move=${kraken_signal['move_usd']:+.0f} | price=${kraken_signal['current_price']:,.0f}")
    if kraken_signal["signal"] == "NONE":
        return []
    trades = []
    for market in markets[:MAX_OPEN_POSITIONS]:
        arb = check_latency_arb(market)
        if arb:
            trades.append({**arb, "market": market, "strategy": "latency_arb"})
    return trades

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    start_kraken_feed()
    time.sleep(5)
    for i in range(6):
        sig = get_kraken_signal()
        print(f"[{i+1}] {sig['signal']} | ${sig['move_usd']:+.2f} ({sig['move_pct']:+.4f}%) | ${sig['current_price']:,.2f} | ticks={sig['ticks_in_window']}")
        time.sleep(10)
    stop_kraken_feed()
