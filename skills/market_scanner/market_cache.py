"""
market_cache.py

Fetches and caches a limited Polymarket market universe.
- Fetches only the first N pages (default 2 pages ≈ 200 markets)
- Filters to active + accepting orders during fetch
- Writes filtered markets to /data/market_cache.json
- Cache refresh is cheap and fast; scanner reads from cache

Run standalone to force-refresh:
    python3 market_cache.py --refresh
"""

import json
import os
import logging
import time
import argparse
from datetime import datetime, timezone
import requests
from pathlib import Path

try:
    from dotenv import load_dotenv

    _REPO_ROOT = Path(__file__).resolve().parents[2]
    load_dotenv(_REPO_ROOT / ".env")
except Exception:
    pass

log = logging.getLogger("market_cache")

CACHE_PATH      = os.environ.get("MARKET_CACHE_PATH", "/data/market_cache.json")
CACHE_TTL_MIN   = int(os.environ.get("CACHE_TTL_MINUTES", "15"))
PAGE_DELAY_SEC  = float(os.environ.get("CACHE_PAGE_DELAY", "0.2"))
BTC_ONLY_KEYWORDS = [kw.strip().lower() for kw in os.environ.get("BTC_ONLY_KEYWORDS", "bitcoin,btc,$btc,xbt,₿").split(",") if kw.strip()]
BTC_MAX_HOURS = float(os.environ.get("BTC_MAX_HOURS", "48"))  # cache enough; scanner can still apply 24h
TARGET_BTC_MARKETS = int(os.environ.get("TARGET_BTC_MARKETS", "200"))

GAMMA_BASE = "https://gamma-api.polymarket.com"
BTC_5M_PREFIX = os.environ.get("BTC_5M_PREFIX", "btc-updown-5m-")
BTC_15M_PREFIX = os.environ.get("BTC_15M_PREFIX", "btc-updown-15m-")
BTC_LOOKBACK_HOURS = float(os.environ.get("BTC_LOOKBACK_HOURS", "1"))
BTC_HORIZON_HOURS = float(os.environ.get("BTC_HORIZON_HOURS", "6"))
LEVEL_MAX_PAGES = int(os.environ.get("LEVEL_MAX_PAGES", "5"))
TARGET_LEVEL_MARKETS = int(os.environ.get("TARGET_LEVEL_MARKETS", "50"))
ORACLE_MAX_PAGES = int(os.environ.get("ORACLE_MAX_PAGES", "10"))
TARGET_ORACLE_MARKETS = int(os.environ.get("TARGET_ORACLE_MARKETS", "50"))
# SERIES_SLUGS unused (CLOB /markets does not support series_slug filtering reliably)
DEFAULT_MAX_PAGES = int(os.environ.get("MARKET_CACHE_MAX_PAGES", "30"))


def _is_cache_fresh() -> bool:
    p = Path(CACHE_PATH)
    if not p.exists():
        return False
    age_minutes = (time.time() - p.stat().st_mtime) / 60
    return age_minutes < CACHE_TTL_MIN


def _generate_slugs(prefix: str, step_sec: int) -> list[str]:
    import time as _time
    now = int(_time.time())
    start_ts = now - int(BTC_LOOKBACK_HOURS * 3600)
    end_ts = now + int(BTC_HORIZON_HOURS * 3600)
    # align to step
    start_ts = (start_ts // step_sec) * step_sec
    slugs = []
    for ts in range(start_ts, end_ts + 1, step_sec):
        slugs.append(f"{prefix}{ts}")
    return slugs


def _gamma_event_to_market(event: dict) -> dict | None:
    markets = event.get('markets') or []
    if not markets:
        return None
    m = markets[0]
    outcomes = m.get('outcomes') or []
    prices = m.get('outcomePrices') or []
    token_ids = m.get('clobTokenIds') or []

    # Gamma sometimes returns these as JSON-encoded strings
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except Exception:
            outcomes = []
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except Exception:
            prices = []
    if isinstance(token_ids, str):
        try:
            token_ids = json.loads(token_ids)
        except Exception:
            token_ids = []
    if len(outcomes) < 2 or len(prices) < 2 or len(token_ids) < 2:
        return None

    return {
        'question': m.get('question') or event.get('title') or '',
        'condition_id': m.get('conditionId') or '',
        'slug': m.get('slug') or '',
        'accepting_orders': bool(m.get('acceptingOrders')),
        'end_date_iso': m.get('endDate') or m.get('endDateIso') or '',
        'volume24hr': m.get('volume24hr') or 0,
        'tokens': [
            {'token_id': token_ids[0], 'outcome': outcomes[0], 'price': float(prices[0])},
            {'token_id': token_ids[1], 'outcome': outcomes[1], 'price': float(prices[1])},
        ],
    }


def _fetch_markets(poly, max_pages: int) -> list:
    """Gamma-seeded fetch for BTC 5m + 15m. max_pages is ignored (kept for interface)."""
    results = []
    seen = set()

    slug_sets = [
        (_generate_slugs(BTC_5M_PREFIX, 300), '5m'),
        (_generate_slugs(BTC_15M_PREFIX, 900), '15m'),
    ]

    for slugs, _label in slug_sets:
        for slug in slugs:
            try:
                r = requests.get(f"{GAMMA_BASE}/events", params={'slug': slug}, timeout=10)
                time.sleep(PAGE_DELAY_SEC)
                r.raise_for_status()
                arr = r.json() if r.text else []
                if not arr:
                    continue
                event = arr[0]
                market = _gamma_event_to_market(event)
                if not market:
                    continue
                if not market.get('accepting_orders'):
                    continue
                ql = (market.get('question') or '').lower()
                if not any(kw in ql for kw in BTC_ONLY_KEYWORDS):
                    continue
                cid = market.get('condition_id')
                if cid in seen:
                    continue
                seen.add(cid)
                market["market_type"] = f"micro_{_label}"
                results.append(market)
                if len(results) >= TARGET_BTC_MARKETS:
                    return results
            except Exception:
                continue

    return results





def _fetch_oracle_markets(max_pages: int = ORACLE_MAX_PAGES) -> list:
    """Fetch short-horizon crypto price markets that resolve via Chainlink/oracle (mechanical)."""
    results = []
    cursor = "MA=="
    page = 0
    now = datetime.now(timezone.utc)

    while page < max_pages and len(results) < TARGET_ORACLE_MARKETS:
        try:
            params = {}
            if cursor:
                params["next_cursor"] = cursor
            r = requests.get("https://clob.polymarket.com/markets", params=params, timeout=12)
            r.raise_for_status()
            j = r.json()
        except Exception as e:
            log.error(f"Oracle page fetch failed cursor {cursor}: {e}")
            break

        data = j.get("data", [])
        cursor = j.get("next_cursor", "")

        for m in data:
            try:
                if not m.get("accepting_orders", False):
                    continue
                q = (m.get("question") or "")
                ql = q.lower()
                desc = (m.get("description") or "").lower()

                # must look like a mechanical oracle-resolved price market
                if "chainlink" not in desc and "oracle" not in desc:
                    continue
                if not any(kw in ql for kw in ["btc", "bitcoin", "eth", "ethereum", "sol", "solana"]):
                    continue

                end_str = m.get("end_date_iso")
                if not end_str:
                    continue
                end = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
                hours_left = (end - now).total_seconds() / 3600
                if hours_left < 0 or hours_left > 24:
                    continue

                m2 = dict(m)
                m2["market_type"] = "oracle"
                results.append(m2)
            except Exception:
                continue

        if not cursor:
            break
        page += 1
        time.sleep(PAGE_DELAY_SEC)

    return results

def _fetch_level_markets(max_pages: int = LEVEL_MAX_PAGES) -> list:
    """Fetch BTC level/touch/reach markets from CLOB global feed."""
    results = []
    cursor = "MA=="
    page = 0
    now = datetime.now(timezone.utc)

    while page < max_pages and len(results) < TARGET_LEVEL_MARKETS:
        try:
            params = {}
            if cursor:
                params["next_cursor"] = cursor
            r = requests.get("https://clob.polymarket.com/markets", params=params, timeout=12)
            r.raise_for_status()
            j = r.json()
        except Exception as e:
            log.error(f"Level page fetch failed cursor {cursor}: {e}")
            break

        data = j.get("data", [])
        cursor = j.get("next_cursor", "")

        for m in data:
            try:
                if not m.get("accepting_orders", False):
                    continue
                q = (m.get("question") or "")
                ql = q.lower()
                if not any(kw in ql for kw in BTC_ONLY_KEYWORDS):
                    continue
                if "up or down" in ql or "updown" in ql:
                    continue
                # keep any non-micro BTC market within 24h (scanner will decide)

                end_str = m.get("end_date_iso")
                if not end_str:
                    continue
                end = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
                hours_left = (end - now).total_seconds() / 3600
                if hours_left < 0 or hours_left > 24:
                    continue

                # keep as-is but tag type
                m2 = dict(m)
                m2["market_type"] = "level"
                results.append(m2)
            except Exception:
                continue

        if not cursor:
            break
        page += 1
        time.sleep(PAGE_DELAY_SEC)

    return results


def _fetch_politics_events(max_events: int = 30) -> list:
    """Lightweight Gamma tag fetch for politics/elections (best-effort)."""
    results = []
    try:
        r = requests.get(
            f"{GAMMA_BASE}/events",
            params={"tag_slug": "politics", "limit": max_events, "active": "true"},
            timeout=12,
        )
        r.raise_for_status()
        body = r.json()
        events = body if isinstance(body, list) else body.get("data") or body.get("events") or []
    except Exception as e:
        log.debug(f"Politics events fetch failed: {e}")
        return results

    seen = set()
    for ev in events or []:
        m = _gamma_event_to_market(ev)
        if not m or not m.get("accepting_orders"):
            continue
        cid = m.get("condition_id")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        m["market_type"] = "politics"
        results.append(m)
    return results


def refresh_cache(poly, max_pages: int = DEFAULT_MAX_PAGES) -> list:
    log.info(f"Refreshing market cache — fetching up to {max_pages} pages")
    start = time.time()
    markets = _fetch_markets(poly, max_pages=max_pages)
    if os.environ.get("ENABLE_EXTENDED_MARKET_CACHE", "true").lower() == "true":
        try:
            markets = list(markets)
            extra = _fetch_oracle_markets() + _fetch_level_markets() + _fetch_politics_events()
            seen = {m.get("condition_id") for m in markets if m.get("condition_id")}
            for m in extra:
                cid = m.get("condition_id")
                if cid and cid not in seen:
                    seen.add(cid)
                    markets.append(m)
        except Exception as e:
            log.warning(f"Extended cache merge failed: {e}")
    elapsed = time.time() - start

    Path(CACHE_PATH).parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "count": len(markets),
        "markets": markets,
    }
    with open(CACHE_PATH, "w") as f:
        json.dump(payload, f)

    log.info(f"Cache refreshed: {len(markets)} markets in {elapsed:.1f}s → {CACHE_PATH}")
    return markets


def load_markets(poly) -> list:
    if _is_cache_fresh():
        try:
            with open(CACHE_PATH) as f:
                payload = json.load(f)
            return payload.get("markets", [])
        except Exception as e:
            log.warning(f"Cache read failed: {e} — refreshing")
    return refresh_cache(poly)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    env_path = "/root/polymarket_bot/.env"
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())

    from py_clob_client import ClobClient
    poly = ClobClient(
        host="https://clob.polymarket.com",
        chain_id=137,
        key=os.environ["POLY_PRIVATE_KEY"],
        signature_type=2,
    )
    poly.set_api_creds(poly.derive_api_key())

    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="Force cache refresh")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, help="Pages to fetch")
    args = parser.parse_args()

    max_pages = args.max_pages
    markets = refresh_cache(poly, max_pages=max_pages) if args.refresh else load_markets(poly)
    print(f"Total markets cached: {len(markets)}")
