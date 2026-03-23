"""
Pluggable market scanners. Each scanner exposes .scan(poly, claude, bankroll, markets) -> list[dict].
"""

from __future__ import annotations

from typing import Any


def all_registered() -> list[Any]:
    from crypto_scanner import CryptoScanner
    from politics_scanner import PoliticsScanner

    return [CryptoScanner(), PoliticsScanner()]
