"""
Crypto-oriented Polymarket scanner: oracle / level markets + spot context.
Controlled by runtime_config strategies.crypto, or ENABLE_CRYPTO_SCANNER in .env when crypto is unset.
"""

from __future__ import annotations

import logging
from helpers import get_btc_oracle, get_btc_spot, get_btc_momentum
from runtime_config import strategy_enabled

log = logging.getLogger("crypto_scanner")


class CryptoScanner:
    name = "crypto"

    def scan(self, poly, claude, bankroll: float, markets: list[dict]) -> list[dict]:
        if not strategy_enabled("crypto"):
            return []
        spot = get_btc_spot()
        mom = get_btc_momentum(last_n=3)
        oracle = get_btc_oracle()
        signals: list[dict] = []

        for m in markets:
            mt = (m.get("market_type") or "").lower()
            if mt not in ("oracle", "level"):
                continue
            q = (m.get("question") or "")
            ql = q.lower()
            if "btc" not in ql and "bitcoin" not in ql:
                continue
            try:
                yes = float(m["tokens"][0]["price"])
            except Exception:
                continue
            edge = abs(yes - 0.5)
            if edge < 0.08:
                continue
            signals.append({
                "question": q[:120],
                "signal": "BUY_YES" if yes < 0.45 else "WATCH",
                "edge_pct": round(edge * 100, 2),
                "confidence": min(0.9, 0.5 + edge),
                "strategy": "crypto_scanner",
                "reasoning": f"BTC spot ${spot:,.0f} | mom {mom.get('volatility', 0)} | oracle_pts={len(oracle.get('points') or [])}",
                "market_price": yes,
                "bet_usd": 0.0,
            })

        if not signals and oracle.get("points"):
            signals.append({
                "question": "BTC oracle curve (context)",
                "signal": "INFO",
                "edge_pct": 0.0,
                "confidence": 0.5,
                "strategy": "crypto_scanner",
                "reasoning": f"Spot ${spot:,.0f} | levels={len(oracle['points'])}",
                "bet_usd": 0.0,
            })

        return signals[:15]
