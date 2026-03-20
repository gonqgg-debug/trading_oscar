"""
backtest.py
Corre el scanner en modo paper trading — sin ejecutar trades reales.
Útil para validar la estrategia antes de poner capital.

Uso:
  python backtest.py --days 7       # simula últimos 7 días de mercados
  python backtest.py --live         # paper trade en tiempo real (no ejecuta)
"""

import argparse
import json
import logging
import os
import time
from datetime import datetime, timezone

from anthropic import Anthropic
from py_clob_client import ClobClient

from helpers import get_btc_spot, get_btc_delta, fetch_news_summary
from market_scanner import (
    SYSTEM_PROMPT, filter_markets, analyze_market,
    MIN_EDGE, MIN_CONFIDENCE, TRADE_SIZE_USD,
)

log = logging.getLogger("backtest")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

claude = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

class PaperTrader:
    def __init__(self, starting_capital: float = 100.0):
        self.capital = starting_capital
        self.trades  = []
        self.scans   = 0

    def simulate_trade(self, market: dict, analysis: dict):
        """Registra un trade simulado (sin ejecutarlo)."""
        price = float(market["tokens"][0]["price"])
        size  = TRADE_SIZE_USD / price
        self.trades.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "question": market["question"][:60],
            "side": analysis["recommendation"],
            "price": price,
            "size": size,
            "edge": analysis["edge"],
            "confidence": analysis["confidence"],
            "reasoning": analysis["reasoning"],
        })
        log.info(f"[PAPER] {analysis['recommendation']} @ {price:.2f} | edge={analysis['edge']:.2f} conf={analysis['confidence']:.2f}")

    def print_summary(self):
        total = len(self.trades)
        buy_yes = sum(1 for t in self.trades if t["side"] == "BUY_YES")
        buy_no  = sum(1 for t in self.trades if t["side"] == "BUY_NO")
        avg_edge = sum(t["edge"] for t in self.trades) / total if total else 0
        avg_conf = sum(t["confidence"] for t in self.trades) / total if total else 0

        print("\n" + "─"*50)
        print(f"📊 Backtest Summary")
        print(f"─"*50)
        print(f"Total scans:    {self.scans}")
        print(f"Trades signaled: {total}")
        print(f"  BUY_YES: {buy_yes}  |  BUY_NO: {buy_no}")
        print(f"Avg edge:       {avg_edge:.3f}")
        print(f"Avg confidence: {avg_conf:.3f}")
        print(f"Capital at risk: ${total * TRADE_SIZE_USD:.2f} (if all executed)")
        print("─"*50)
        if self.trades:
            print("\nTop 5 signals by edge:")
            top = sorted(self.trades, key=lambda x: abs(x["edge"]), reverse=True)[:5]
            for t in top:
                print(f"  {t['side']:8} edge={t['edge']:.2f} conf={t['confidence']:.2f} | {t['question'][:45]}")
        print()

def run_live_paper(scans: int = 12, interval_seconds: int = 300):
    """
    Paper trade en tiempo real: corre N scans con intervalo,
    no ejecuta órdenes pero loguea todo.
    """
    poly = ClobClient(
        host="https://clob.polymarket.com",
        chain_id=137,
        key=os.environ["POLY_PRIVATE_KEY"],
        signature_type=2,
    )
    paper = PaperTrader()

    log.info(f"Starting paper trading: {scans} scans × {interval_seconds}s interval")

    for i in range(scans):
        log.info(f"\n─── Paper Scan {i+1}/{scans} ───")
        paper.scans += 1

        btc_price = get_btc_spot()
        btc_delta = get_btc_delta()

        try:
            raw = poly.get_markets(next_cursor="MA==")
            markets = filter_markets(raw.get("data", []))
        except Exception as e:
            log.error(f"Market fetch failed: {e}")
            continue

        for market in markets:
            analysis = analyze_market(market, btc_price, btc_delta)
            if analysis is None:
                continue
            if analysis["edge"] > MIN_EDGE and analysis["confidence"] > MIN_CONFIDENCE:
                paper.simulate_trade(market, analysis)
            time.sleep(1)

        if i < scans - 1:
            log.info(f"Waiting {interval_seconds}s for next scan...")
            time.sleep(interval_seconds)

    paper.print_summary()

    # Guardar resultados
    output = f"paper_trades_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.json"
    with open(output, "w") as f:
        json.dump(paper.trades, f, indent=2)
    log.info(f"Results saved to {output}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Polymarket bot backtester")
    parser.add_argument("--scans", type=int, default=6, help="Number of scan iterations")
    parser.add_argument("--interval", type=int, default=60, help="Seconds between scans (use 300 for real simulation)")
    args = parser.parse_args()
    run_live_paper(scans=args.scans, interval_seconds=args.interval)
