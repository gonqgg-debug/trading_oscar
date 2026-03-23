"""
Political markets — MiroFish hook (placeholder until API URL/key configured).
"""

from __future__ import annotations

import logging
import os

import requests

from runtime_config import strategy_enabled

log = logging.getLogger("politics_scanner")


class PoliticsScanner:
    name = "politics"

    def scan(self, poly, claude, bankroll: float, markets: list[dict]) -> list[dict]:
        if not strategy_enabled("politics"):
            return []
        _ = os.environ.get("MIROFISH_API_URL", "").strip()
        return _local_politics_signals(markets)


def _local_politics_signals(markets: list[dict]) -> list[dict]:
    out: list[dict] = []
    for m in markets:
        if (m.get("market_type") or "").lower() != "politics":
            continue
        q = m.get("question") or ""
        try:
            yes = float(m["tokens"][0]["price"])
        except Exception:
            continue
        out.append({
            "question": q[:120],
            "signal": "WATCH",
            "edge_pct": round(abs(yes - 0.5) * 100, 2),
            "confidence": 0.55,
            "strategy": "politics_scanner",
            "reasoning": "Politics market (MiroFish disabled — configure MIROFISH_API_URL)",
            "market_price": yes,
            "bet_usd": 0.0,
        })
    return out[:20]


def get_political_probability_mirofish(market_question: str, seed_text: str) -> tuple[float | None, str]:
    """Call MiroFish-compatible HTTP endpoint if configured."""
    api = os.environ.get("MIROFISH_API_URL", "").strip()
    key = os.environ.get("MIROFISH_API_KEY", "").strip()
    if not api:
        return None, "no_api"
    try:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        r = requests.post(
            api,
            json={"query": market_question, "seed": seed_text[:8000]},
            headers=headers,
            timeout=60,
        )
        r.raise_for_status()
        j = r.json()
        p = j.get("probability")
        if p is None and isinstance(j.get("prediction"), dict):
            p = j["prediction"].get("probability")
        return (float(p) if p is not None else None, "ok")
    except Exception as e:
        log.warning(f"MiroFish request failed: {e}")
        return None, str(e)
