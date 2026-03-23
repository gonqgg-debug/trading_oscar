"""
backtest.py — Brier / calibration evaluation harness (read-only for autoresearch).

Primary mode: average Brier score from resolved trades in SQLite.

Legacy: --legacy runs the old paper scan loop (Claude on BTC micro markets).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone

log = logging.getLogger("backtest")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def run_brier_evaluation(min_trades: int = 20) -> float:
    from memory import TradeMemory

    mem = TradeMemory()
    n = mem.conn.execute(
        "SELECT COUNT(*) FROM trades WHERE resolved=1 AND brier_score IS NOT NULL"
    ).fetchone()[0]
    if int(n) < min_trades:
        print(f"INSUFFICIENT_DATA: only {n} trades, need {min_trades}", file=sys.stderr)
        sys.exit(1)
    row = mem.conn.execute(
        "SELECT AVG(brier_score) FROM trades WHERE resolved=1 AND brier_score IS NOT NULL"
    ).fetchone()
    avg_b = float(row[0] or 0.0)
    print(f"brier_score:{avg_b:.6f}")
    print(f"trades_evaluated:{int(n)}")
    return avg_b


def run_legacy_paper(scans: int, interval_seconds: int) -> None:
    from py_clob_client import ClobClient

    from helpers import get_btc_spot, get_btc_delta
    from market_scanner import (
        filter_markets,
        analyze_market,
        MIN_EDGE,
        MIN_CONFIDENCE,
    )

    poly = ClobClient(
        host="https://clob.polymarket.com",
        chain_id=137,
        key=os.environ["POLY_PRIVATE_KEY"],
        signature_type=2,
    )
    try:
        poly.set_api_creds(poly.derive_api_key())
    except Exception:
        pass

    trades: list[dict] = []
    for i in range(scans):
        log.info("Paper scan %s/%s", i + 1, scans)
        btc_price = get_btc_spot()
        btc_delta = get_btc_delta()
        try:
            raw = poly.get_markets(next_cursor="MA==")
            markets = filter_markets(raw.get("data", []))
        except Exception as e:
            log.error("Market fetch failed: %s", e)
            continue
        from helpers import get_btc_oracle

        oracle = get_btc_oracle()
        for market in markets:
            analysis = analyze_market(market, btc_price, btc_delta, oracle)
            if analysis is None:
                continue
            if analysis["edge"] > MIN_EDGE and analysis["confidence"] > MIN_CONFIDENCE:
                price = float(market["tokens"][0]["price"])
                trades.append(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "question": market["question"][:60],
                        "side": analysis["recommendation"],
                        "price": price,
                        "edge": analysis["edge"],
                    }
                )
            time.sleep(1)
        if i < scans - 1:
            time.sleep(interval_seconds)
    out = os.path.join(_repo_root(), f"paper_trades_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.json")
    with open(out, "w") as f:
        json.dump(trades, f, indent=2)
    log.info("Legacy paper results → %s", out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Oscar evaluation harness")
    parser.add_argument("--min-trades", type=int, default=20, help="Minimum resolved rows with Brier")
    parser.add_argument("--legacy", action="store_true", help="Run old paper scan loop")
    parser.add_argument("--scans", type=int, default=6)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.legacy:
        run_legacy_paper(args.scans, args.interval)
    else:
        run_brier_evaluation(min_trades=args.min_trades)
