"""
helpers.py
Utilidades para market_scanner:
- get_btc_spot(): precio actual BTCUSDT desde Binance
- get_btc_delta(): variación porcentual 5min
- fetch_news_summary(): headlines relevantes via NewsAPI o fallback Exa
- send_telegram(): envía mensajes al bot de Telegram
"""

import os
import time
import logging
import requests
from exa_py import Exa
from exa_py.api import ContentsOptions, HighlightsContentsOptions

from collections import deque
import statistics

log = logging.getLogger("helpers")

EXA_API_KEY = os.environ.get("EXA_API_KEY")
_exa_client = Exa(api_key=EXA_API_KEY) if EXA_API_KEY else None

# Cache simple en memoria para no spamear APIs
_price_cache = {"price": None, "ts": 0, "deltas": deque(maxlen=10), "prices": deque(maxlen=20)}
_news_cache  = {}

COINGECKO_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"
COINGECKO_CHART_URL = "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
NEWSAPI_URL  = "https://newsapi.org/v2/everything"
EXA_URL      = "https://api.exa.ai/search"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"

# ─────────────────────────────────────────
# BTC SPOT PRICE (via CoinGecko)
# ─────────────────────────────────────────
def get_btc_spot(symbol: str = "BTCUSDT") -> float:
    """
    Precio spot de BTC desde CoinGecko (free API, no key required).
    Cachea por 30 segundos para no hacer dos llamadas por scan.
    """
    now = time.time()
    if _price_cache["price"] and (now - _price_cache["ts"]) < 30:
        return _price_cache["price"]
    try:
        headers = {"accept": "application/json"}
        r = requests.get(
            COINGECKO_PRICE_URL,
            params={"ids": "bitcoin", "vs_currencies": "usd"},
            headers=headers,
            timeout=8,
        )
        r.raise_for_status()
        price = float(r.json()["bitcoin"]["usd"])
        # Preserve previous price for delta calculation across scans
        if _price_cache.get("price"):
            _price_cache["prev_price"] = _price_cache["price"]
        # track deltas for momentum/volatility
        try:
            if _price_cache.get("prev_price") and price and _price_cache["prev_price"]>0:
                d=((price-_price_cache["prev_price"])/_price_cache["prev_price"])*100
                _price_cache["deltas"].append(round(d,4))
        except Exception:
            pass
        _price_cache["prices"].append(price)
        _price_cache.update({"price": price, "ts": now})
        return price
    except Exception as e:
        log.warning(f"CoinGecko price fetch failed: {e}")
        return _price_cache.get("price") or 0.0

def get_btc_delta(symbol: str = "BTCUSDT", interval: str = "5m", limit: int = 2) -> float:
    """Variación porcentual de BTC via CoinGecko OHLC."""
    return get_btc_momentum().get("deltas", [0.0])[-1] if get_btc_momentum().get("deltas") else 0.0

_momentum_cache = {"data": None, "ts": 0}

def get_btc_momentum(last_n: int = 3) -> dict:
    import time
    now = time.time()
    if _momentum_cache["data"] and (now - _momentum_cache["ts"]) < 290:
        return _momentum_cache["data"]
    try:
        r = requests.get(
            "https://api.coingecko.com/api/v3/coins/bitcoin/ohlc",
            params={"vs_currency": "usd", "days": "1"},
            timeout=8,
        )
        r.raise_for_status()
        candles = r.json()
        if not isinstance(candles, list) or len(candles) < 4:
            return {"deltas": [], "volatility": 0.0}
        closes = [float(c[4]) for c in candles[-4:]]
        deltas = [round(((closes[i+1]-closes[i])/closes[i])*100, 4) for i in range(len(closes)-1)]
        if not deltas:
            return {"deltas": [], "volatility": 0.0}
        vol = round(sum(abs(d) for d in deltas)/len(deltas), 4)
        result = {"deltas": deltas, "volatility": vol}
        _momentum_cache["data"] = result
        _momentum_cache["ts"] = time.time()
        return result
    except Exception as e:
        log.warning(f"momentum fetch failed: {e}")
        return {"deltas": [], "volatility": 0.0}

# ─────────────────────────────────────────
# NEWS
# ─────────────────────────────────────────
def fetch_news_summary(question: str, news_api_key: str = "", max_articles: int = 3) -> str:
    """
    Fetches relevant headlines via Exa (fallback to NewsAPI/existing methods if unavailable).
    Cachea por 5 minutos (mismo mercado).
    """
    cache_key = question[:80]
    cached = _news_cache.get(cache_key)
    if cached and (time.time() - cached["ts"]) < 300:
        return cached["text"]

    summary = ""

    if _exa_client:
        try:
            contents = ContentsOptions(
                highlights=HighlightsContentsOptions(
                    max_characters=2000,
                    query=question,
                )
            )
            resp = _exa_client.search(
                question,
                category="news",
                num_results=max_articles,
                contents=contents,
                max_age_hours=1,
            )
            lines = []
            for result in resp.results:
                highlight_text = ""
                if getattr(result, "highlights", None):
                    highlight_text = " ".join(h.text for h in result.highlights if getattr(h, "text", None))
                lines.append(f"- {result.title} ({result.url}) {highlight_text[:280]}")
            summary = "\n".join(lines)
        except Exception as e:
            log.debug(f"Exa search failed: {e}")

    if not summary and news_api_key:
        summary = _fetch_newsapi(question, news_api_key, max_articles)

    if not summary:
        summary = _fetch_exa(question, max_articles)

    if not summary:
        summary = "No recent news found."

    _news_cache[cache_key] = {"text": summary, "ts": time.time()}
    return summary

def _fetch_newsapi(question: str, api_key: str, max_articles: int) -> str:
    """Headlines de NewsAPI.org"""
    # Extraer palabras clave (evitar stop words)
    stop = {"will","the","a","an","in","on","at","of","for","to","be","is","are","was"}
    keywords = [w for w in question.split() if w.lower() not in stop][:5]
    query = " ".join(keywords)
    try:
        r = requests.get(
            NEWSAPI_URL,
            params={
                "q": query,
                "sortBy": "publishedAt",
                "pageSize": max_articles,
                "language": "en",
                "apiKey": api_key,
            },
            timeout=8,
        )
        r.raise_for_status()
        articles = r.json().get("articles", [])
        if not articles:
            return ""
        headlines = [f"- {a['title']} ({a['source']['name']})" for a in articles]
        return "\n".join(headlines)
    except Exception as e:
        log.debug(f"NewsAPI failed: {e}")
        return ""

def _fetch_exa(question: str, max_articles: int) -> str:
    """Exa.ai semantic search — funciona sin key para un número limitado de queries."""
    exa_key = os.environ.get("EXA_API_KEY", "")
    if not exa_key:
        return ""
    try:
        r = requests.post(
            EXA_URL,
            json={
                "query": question,
                "num_results": max_articles,
                "use_autoprompt": True,
                "type": "neural",
            },
            headers={"x-api-key": exa_key, "Content-Type": "application/json"},
            timeout=8,
        )
        r.raise_for_status()
        results = r.json().get("results", [])
        headlines = [f"- {res.get('title', '')} ({res.get('url', '')[:40]})" for res in results]
        return "\n".join(headlines)
    except Exception as e:
        log.debug(f"Exa.ai failed: {e}")
        return ""

# ─────────────────────────────────────────
# TELEGRAM
# ─────────────────────────────────────────
def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """
    Envía mensaje de texto a Telegram.
    Retorna True si fue exitoso.
    """
    if not token or not chat_id:
        log.warning("Telegram not configured, skipping message.")
        return False
    try:
        url = TELEGRAM_URL.format(token=token)
        r = requests.post(
            url,
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        r.raise_for_status()
        return True
    except Exception as e:
        log.error(f"Telegram send failed: {e}")
        return False

def send_telegram_alert(token: str, chat_id: str, title: str, body: str) -> bool:
    """Helper para alertas formateadas."""
    msg = f"<b>{title}</b>\n\n{body}"
    return send_telegram(token, chat_id, msg)


# ─────────────────────────────────────────
# BTC ORACLE (Polymarket distribution)
# ─────────────────────────────────────────
def get_btc_oracle() -> dict:
    """
    Uses Polymarket event 'what-price-will-bitcoin-hit-in-march-2026' as an oracle.
    Builds a tail curve P(reach >= level) from YES prices of each threshold market.
    """
    try:
        slug = "what-price-will-bitcoin-hit-in-march-2026"
        r = requests.get("https://gamma-api.polymarket.com/events", params={"slug": slug}, timeout=12)
        r.raise_for_status()
        ev = r.json()[0]

        points = []
        import re
        for m in ev.get("markets", []):
            q = m.get("question") or ""
            mth = re.search(r"\$([0-9][0-9,]*)", q)
            if not mth:
                continue
            level = int(mth.group(1).replace(",", ""))

            prices = m.get("outcomePrices")
            if isinstance(prices, str):
                try:
                    prices = json.loads(prices)
                except Exception:
                    continue
            if not isinstance(prices, (list, tuple)) or len(prices) < 1:
                continue

            p_yes = float(prices[0])
            points.append({"level": level, "p_reach": round(p_yes, 4)})

        points.sort(key=lambda x: x["level"])
        return {
            "event_slug": slug,
            "points": points,
            "note": "p_reach ~= P(BTC reaches >= level in March) from Polymarket YES prices",
        }
    except Exception as e:
        log.debug(f"BTC oracle fetch failed: {e}")
        return {"event_slug": "what-price-will-bitcoin-hit-in-march-2026", "points": []}
