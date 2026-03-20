"""
weather_trader.py — Oscar Weather Module (enhanced)
Slots into /root/polymarket_bot/skills/market_scanner/

Strategy:
  1. Pull NOAA hourly forecast for target cities (free, no API key)
  2. Find matching Polymarket temperature bucket markets
  3. Buy when NOAA probability > 70% AND market price < 0.15
  4. Sell when price corrects above 0.45
  5. Skip if confidence is low or edge < MIN_EDGE

Enhancements vs original:
  - 30-min forecast cache (avoid hammering NOAA on every scan)
  - Hardcoded fallback grid URLs if dynamic lookup fails
  - Exit scanner for open weather positions
"""

import requests
import json
import logging
import re
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# ─── Config ───────────────────────────────────────────────────────────────────

CITIES = [
    {"name": "NYC",     "lat": 40.7128, "lon": -74.0060},
    {"name": "Chicago", "lat": 41.8781, "lon": -87.6298},
    {"name": "Miami",   "lat": 25.7617, "lon": -80.1918},
    {"name": "Dallas",  "lat": 32.7767, "lon": -96.7970},
    {"name": "Seattle", "lat": 47.6062, "lon": -122.3321},
    {"name": "Atlanta", "lat": 33.7490, "lon": -84.3880},
]

# Fallback hardcoded grid URLs in case dynamic lookup fails
NOAA_FALLBACK_URLS = {
    "NYC":     "https://api.weather.gov/gridpoints/OKX/33,37/forecast/hourly",
    "Chicago": "https://api.weather.gov/gridpoints/LOT/74,73/forecast/hourly",
    "Miami":   "https://api.weather.gov/gridpoints/MFL/110,50/forecast/hourly",
    "Dallas":  "https://api.weather.gov/gridpoints/FWD/85,61/forecast/hourly",
    "Seattle": "https://api.weather.gov/gridpoints/SEW/124,68/forecast/hourly",
    "Atlanta": "https://api.weather.gov/gridpoints/FFC/51,88/forecast/hourly",
}

BUY_THRESHOLD  = 0.15
SELL_THRESHOLD = 0.45
MIN_NOAA_PROB  = 0.70
MIN_EDGE       = 0.04
KELLY_FRACTION = 0.25
CACHE_TTL_SEC  = 1800  # 30 minutes

NOAA_HEADERS = {"User-Agent": "OscarPolymarketBot/1.0"}

# ─── 30-min forecast cache ────────────────────────────────────────────────────

_forecast_cache: dict = {}  # city_name -> {"data": NOAAForecast, "ts": float}


# ─── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class NOAAForecast:
    city: str
    target_date: str
    predicted_high_f: float
    predicted_low_f: float
    confidence: str
    raw_periods: list


@dataclass
class WeatherSignal:
    city: str
    market_question: str
    market_id: str
    noaa_prob: float
    market_price: float
    edge: float
    ev_per_dollar: float
    kelly_fraction: float
    bet_size: float
    direction: str
    reason: str


# ─── NOAA fetch with cache + fallback ─────────────────────────────────────────

def _noaa_grid_url(city: dict) -> Optional[str]:
    """Resolve lat/lon to NOAA grid URL. Falls back to hardcoded if lookup fails."""
    # Try dynamic lookup first
    url = f"https://api.weather.gov/points/{city['lat']},{city['lon']}"
    try:
        r = requests.get(url, headers=NOAA_HEADERS, timeout=10)
        r.raise_for_status()
        return r.json()["properties"]["forecastHourly"]
    except Exception as e:
        logger.debug(f"NOAA dynamic lookup failed for {city['name']}: {e} — using fallback")

    # Fall back to hardcoded URL
    return NOAA_FALLBACK_URLS.get(city["name"])


def get_noaa_forecast(city: dict) -> Optional[NOAAForecast]:
    """
    Fetch NOAA hourly forecast for a city.
    Results are cached for 30 minutes to avoid hammering the API on every scan.
    """
    city_name = city["name"]
    now = time.time()

    # Return cached forecast if still fresh
    cached = _forecast_cache.get(city_name)
    if cached and (now - cached["ts"]) < CACHE_TTL_SEC:
        return cached["data"]

    grid_url = _noaa_grid_url(city)
    if not grid_url:
        return None

    try:
        r = requests.get(grid_url, headers=NOAA_HEADERS, timeout=15)
        r.raise_for_status()
        periods = r.json()["properties"]["periods"]
    except Exception as e:
        logger.warning(f"NOAA hourly fetch failed for {city_name}: {e}")
        return None

    # Filter to next 48 hours
    dt_now = datetime.now(timezone.utc)
    upcoming = []
    for p in periods:
        try:
            start = datetime.fromisoformat(p["startTime"].replace("Z", "+00:00"))
            hours_ahead = (start - dt_now).total_seconds() / 3600
            if 0 <= hours_ahead <= 48:
                upcoming.append(p)
        except Exception:
            continue

    if not upcoming:
        return None

    temps = [p["temperature"] for p in upcoming]
    predicted_high = max(temps)
    predicted_low  = min(temps)

    earliest_hours = (
        datetime.fromisoformat(upcoming[0]["startTime"].replace("Z", "+00:00")) - dt_now
    ).total_seconds() / 3600

    confidence = "high" if earliest_hours < 24 else "medium"
    target_date = datetime.now().strftime("%Y-%m-%d")

    forecast = NOAAForecast(
        city=city_name,
        target_date=target_date,
        predicted_high_f=predicted_high,
        predicted_low_f=predicted_low,
        confidence=confidence,
        raw_periods=upcoming[:24],
    )

    # Store in cache
    _forecast_cache[city_name] = {"data": forecast, "ts": now}
    return forecast


# ─── Probability estimation ───────────────────────────────────────────────────

def noaa_prob_for_threshold(forecast: NOAAForecast, threshold_f: float, above: bool) -> float:
    """
    Estimate probability using distribution of NOAA hourly forecasts.
    Applies 0.85 shrinkage toward 0.5 for calibration humility.
    """
    temps = [p["temperature"] for p in forecast.raw_periods]
    if not temps:
        return 0.5

    if above:
        hits = sum(1 for t in temps if t >= threshold_f)
    else:
        hits = sum(1 for t in temps if t <= threshold_f)

    raw_prob = hits / len(temps)
    shrink = 0.85
    return round(0.5 + shrink * (raw_prob - 0.5), 3)


# ─── Market parsing ───────────────────────────────────────────────────────────

def parse_weather_market(question: str) -> Optional[dict]:
    """
    Extract city, threshold, and direction from a Polymarket weather question.
    Returns dict with: city, threshold_f, above — or None if not a weather market.
    """
    q = question.lower()

    city_map = {
        "nyc": "NYC", "new york": "NYC",
        "chicago": "Chicago",
        "miami": "Miami",
        "dallas": "Dallas",
        "seattle": "Seattle",
        "atlanta": "Atlanta",
    }
    city_match = None
    for key, canonical in city_map.items():
        if key in q:
            city_match = canonical
            break

    if not city_match:
        return None

    temp_pattern = r"(\d+\.?\d*)\s*°?\s*f"
    match = re.search(temp_pattern, q)
    if not match:
        return None

    threshold_f = float(match.group(1))
    above = any(w in q for w in ["above", "exceed", "over", "reach", "high", "hit"])
    below = any(w in q for w in ["below", "under", "low"])

    if not above and not below:
        return None

    return {"city": city_match, "threshold_f": threshold_f, "above": above}


# ─── Math ─────────────────────────────────────────────────────────────────────

def calculate_weather_trade(noaa_prob: float, market_price: float, bankroll: float) -> dict:
    """EV + Quarter Kelly sizing."""
    ev = noaa_prob * (1 - market_price) - (1 - noaa_prob) * market_price

    if market_price <= 0 or market_price >= 1:
        return {"ev": ev, "kelly_f": 0, "bet_size": 0}

    b = (1 - market_price) / market_price
    raw_kelly = (noaa_prob * b - (1 - noaa_prob)) / b
    kelly_f = max(raw_kelly, 0) * KELLY_FRACTION
    bet_size = bankroll * kelly_f

    return {
        "ev": round(ev, 4),
        "kelly_f": round(kelly_f, 4),
        "bet_size": round(bet_size, 2),
    }


# ─── Main scanner ─────────────────────────────────────────────────────────────

def scan_weather_markets(markets: list, bankroll: float) -> list:
    """
    Main entry point. Called from market_scanner.py on every scan.
    markets: list of Polymarket market dicts (already fetched)
    bankroll: current available capital (respecting 30% reserve)
    Returns: list of WeatherSignal sorted by EV descending (max 3)
    """
    signals = []

    # 1. Fetch NOAA forecasts (cached — only hits API every 30 min)
    forecasts: dict = {}
    for city in CITIES:
        fc = get_noaa_forecast(city)
        if fc:
            forecasts[fc.city] = fc
            logger.info(f"NOAA {fc.city}: high={fc.predicted_high_f}F low={fc.predicted_low_f}F conf={fc.confidence}")

    if not forecasts:
        logger.warning("No NOAA forecasts — skipping weather scan")
        return []

    # 2. Scan markets for weather opportunities
    for market in markets:
        question = market.get("question", "")
        try:
            yes_price = float(market["tokens"][0]["price"])
        except Exception:
            continue

        if yes_price <= 0:
            continue

        parsed = parse_weather_market(question)
        if not parsed:
            continue

        fc = forecasts.get(parsed["city"])
        if not fc or fc.confidence == "low":
            continue

        noaa_prob = noaa_prob_for_threshold(fc, parsed["threshold_f"], parsed["above"])

        if noaa_prob < MIN_NOAA_PROB:
            continue

        if yes_price >= BUY_THRESHOLD:
            continue

        edge = noaa_prob - yes_price
        math = calculate_weather_trade(noaa_prob, yes_price, bankroll)

        if math["ev"] < MIN_EDGE or math["bet_size"] < 2.0:
            continue

        market_id = market.get("condition_id", "")

        logger.info(f"WEATHER SIGNAL: BUY_YES | edge={edge:.3f} | {question[:60]}")
        logger.info(f"  NOAA: {fc.predicted_high_f}F, prob={noaa_prob:.2f} | Market: {yes_price:.2f}")

        signals.append(WeatherSignal(
            city=parsed["city"],
            market_question=question,
            market_id=market_id,
            noaa_prob=noaa_prob,
            market_price=yes_price,
            edge=round(edge, 3),
            ev_per_dollar=math["ev"],
            kelly_fraction=math["kelly_f"],
            bet_size=math["bet_size"],
            direction="BUY_YES",
            reason=f"NOAA {fc.predicted_high_f}F predicted, market at {yes_price:.0%}",
        ))

    signals.sort(key=lambda s: s.ev_per_dollar, reverse=True)
    return signals[:3]


# ─── Exit scanner ─────────────────────────────────────────────────────────────

def check_weather_exits(open_positions: list, poly_client) -> list:
    """
    Check open weather positions for exit conditions.
    Exit when price >= SELL_THRESHOLD (0.45) or collapses to <= 0.05.
    """
    exits = []
    for pos in open_positions:
        if pos.get("strategy") != "weather":
            continue
        try:
            market = poly_client.get_market(pos["market_id"])
            current_price = float(market.get("tokens", [{}])[0].get("price", 0))
        except Exception:
            continue

        if current_price >= SELL_THRESHOLD:
            exits.append({**pos, "current_price": current_price,
                          "reason": f"Target hit: {current_price:.2f} >= {SELL_THRESHOLD}"})
        elif current_price <= 0.05:
            exits.append({**pos, "current_price": current_price,
                          "reason": "Stop-loss: price collapsed to near zero"})

    return exits


# ─── Telegram formatting ──────────────────────────────────────────────────────

def format_weather_signal(signal: WeatherSignal) -> str:
    return (
        f"🌤 Weather Signal\n"
        f"{signal.city} — {signal.market_question[:60]}\n\n"
        f"NOAA prob:    {signal.noaa_prob:.0%}\n"
        f"Market price: {signal.market_price:.0%}\n"
        f"Edge:         +{signal.edge:.0%}\n"
        f"EV/dollar:    ${signal.ev_per_dollar:.3f}\n"
        f"Kelly (1/4):  {signal.kelly_fraction:.1%}\n"
        f"Bet size:     ${signal.bet_size:.2f}\n"
        f"Signal:       {signal.direction}\n\n"
        f"{signal.reason}"
    )


# ─── Test ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Testing NOAA weather forecasts...\n")
    for city in CITIES:
        fc = get_noaa_forecast(city)
        if fc:
            print(f"{fc.city}: high={fc.predicted_high_f}F low={fc.predicted_low_f}F conf={fc.confidence}")
        else:
            print(f"{city['name']}: fetch failed")

    print("\nTesting cache (should be instant)...")
    for city in CITIES[:2]:
        fc = get_noaa_forecast(city)
        print(f"{city['name']} cached: {fc.predicted_high_f}F" if fc else f"{city['name']}: no data")

    print("\nTesting probability estimation...")
    for city in CITIES[:3]:
        fc = get_noaa_forecast(city)
        if fc:
            p = noaa_prob_for_threshold(fc, 70.0, above=True)
            print(f"{fc.city} >70F: {p:.2%} (high={fc.predicted_high_f}F)")

import math
from datetime import timedelta

DAILY_FORECAST_CACHE = {}

def get_noaa_daily_forecast(city: dict) -> list:
    """Get 7-day daily forecast from NOAA."""
    city_name = city["name"]
    now = time.time()
    cached = DAILY_FORECAST_CACHE.get(city_name)
    if cached and (now - cached["ts"]) < 3600:
        return cached["data"]
    try:
        r = requests.get(
            f"https://api.weather.gov/points/{city['lat']},{city['lon']}",
            headers=NOAA_HEADERS, timeout=10,
        )
        r.raise_for_status()
        forecast_url = r.json()["properties"]["forecast"]
        r2 = requests.get(forecast_url, headers=NOAA_HEADERS, timeout=10)
        r2.raise_for_status()
        periods = r2.json()["properties"]["periods"]
        DAILY_FORECAST_CACHE[city_name] = {"data": periods, "ts": now}
        return periods
    except Exception as e:
        logger.warning(f"NOAA daily fetch failed for {city_name}: {e}")
        return []


def get_weather_markets_for_date(city_name: str, date_str: str) -> list:
    """
    Fetch Polymarket temperature bucket markets for a city+date.
    date_str format: "march-22-2026"
    """
    slug = f"highest-temperature-in-{city_name.lower()}-on-{date_str}"
    try:
        r = requests.get(
            "https://gamma-api.polymarket.com/events",
            params={"slug": slug},
            headers={"User-Agent": "oscar-bot"},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
        if data and isinstance(data, list):
            return data[0].get("markets", [])
    except Exception as e:
        logger.debug(f"No weather market for {slug}: {e}")
    return []


def analyze_weather_with_claude(city: str, date: str, noaa_high_f: float, buckets: list, client) -> list:
    """
    Ask Claude to calculate probability distribution across temperature buckets
    given NOAA forecast and return trades with edge.
    """
    import json
    payload = {
        "market_type": "weather_temperature_bucket",
        "city": city,
        "date": date,
        "noaa_forecast": {
            "high_f": noaa_high_f,
            "condition": "Sunny",
            "confidence": "high",
            "days_ahead": 3,
            "typical_error_f": 3.5,
        },
        "market_buckets": buckets,
        "task": (
            "Using a normal distribution centered at the NOAA forecast with std=3.5F, "
            "calculate the true probability for each bucket. "
            "Find buckets where edge (noaa_prob - market_price) > 0.10. "
            "Return JSON only: {\"trades\": [{\"bucket\": str, \"action\": \"BUY\", "
            "\"edge\": float, \"noaa_prob\": float, \"market_price\": float}]}"
        ),
    }
    try:
        system_prompt = open('/root/polymarket_bot/skills/market_scanner/system_prompt.txt').read()
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=800,
            system=system_prompt,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        raw = response.content[0].text.strip()
        if "```" in raw:
            import re
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                raw = match.group(0)
        result = json.loads(raw)
        return result.get("trades", [])
    except Exception as e:
        logger.warning(f"Claude weather analysis failed: {e}")
        return []


def scan_weather_markets_advanced(poly_client, claude_client, bankroll: float) -> list:
    """
    Advanced weather scanner using NOAA daily forecast + Claude bucket analysis.
    Checks next 3 days for each city.
    """
    signals = []
    today = datetime.now()

    for city in CITIES:
        city_name = city["name"]
        periods = get_noaa_daily_forecast(city)
        if not periods:
            continue

        # Check next 3 days
        for days_ahead in range(1, 4):
            target_date = today + timedelta(days=days_ahead)
            date_slug = target_date.strftime("%B-%-d-%Y").lower()  # e.g. "march-22-2026"
            date_label = target_date.strftime("%B %d")

            # Find NOAA forecast for this day
            day_name = target_date.strftime("%A")  # e.g. "Saturday"
            noaa_period = next(
                (p for p in periods if day_name in p.get("name", "") and "Night" not in p["name"]),
                None,
            )
            if not noaa_period:
                continue

            noaa_high = noaa_period["temperature"]
            logger.info(f"NOAA {city_name} {date_label}: {noaa_high}F — {noaa_period['shortForecast']}")

            # Get Polymarket markets for this city+date
            markets = get_weather_markets_for_date(city_name, date_slug)
            if not markets:
                continue

            # Fetch prices from CLOB
            buckets = []
            market_map = {}
            for m in markets:
                cid = m.get("conditionId") or m.get("conditn_id")
                if not cid:
                    continue
                try:
                    data = poly_client.get_market(cid)
                    tokens = data.get("tokens", [])
                    yes_price = float(tokens[0].get("price", 0)) if tokens else 0
                    if yes_price > 0:
                        question = m.get("question", "")
                        buckets.append({"bucket": question[35:55], "yes_price": yes_price})
                        market_map[question[35:55]] = {"market": m, "cid": cid, "yes_price": yes_price}
                except Exception:
                    continue

            if not buckets:
                continue

            # Ask Claude for analysis
            trades = analyze_weather_with_claude(city_name, date_label, noaa_high, buckets, claude_client)

            for trade in trades:
                bucket_key = trade.get("bucket", "")
                mkt_data = market_map.get(bucket_key)
                if not mkt_data:
                    continue

                edge = trade.get("edge", 0)
                noaa_prob = trade.get("noaa_prob", 0)
                yes_price = trade.get("market_price", mkt_data["yes_price"])

                math_result = calculate_weather_trade(noaa_prob, yes_price, bankroll)

                if math_result["bet_size"] < 2.0:
                    continue

                logger.info(f"WEATHER TRADE: {city_name} {date_label} {bucket_key} | edge={edge:.3f} | NOAA={noaa_prob:.2%} vs market={yes_price:.2%}")

                signals.append(WeatherSignal(
                    city=city_name,
                    market_question=f"Highest temp in {city_name} on {date_label}: {bucket_key}",
                    market_id=mkt_data["cid"],
                    noaa_prob=noaa_prob,
                    market_price=yes_price,
                    edge=round(edge, 3),
                    ev_per_dollar=math_result["ev"],
                    kelly_fraction=math_result["kelly_f"],
                    bet_size=math_result["bet_size"],
                    direction="BUY_YES",
                    reason=f"NOAA {noaa_high}F forecast, Claude estimates {noaa_prob:.0%} vs market {yes_price:.0%}",
                ))

    signals.sort(key=lambda s: s.ev_per_dollar, reverse=True)
    return signals[:5]
