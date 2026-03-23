"""
Oscar weather module — airport-aligned forecasts, Open-Meteo + METAR, Gamma slugs,
unified bucket parsing, execution filters, calibration snapshots, and exit logic.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests
from urllib.parse import quote

from runtime_config import effective_risk, effective_weather

logger = logging.getLogger(__name__)


def effective_min_edge_for_ask(ask: float, ew: dict) -> float:
    """Higher required model–market edge when YES is cheap (tail buckets, wide noise)."""
    base = float(ew.get("min_bucket_model_edge", 0.10))
    th = float(ew.get("low_price_edge_threshold", 0.10))
    if ask < th:
        return float(ew.get("min_bucket_model_edge_low_price", 0.12))
    return base

# ─── Cities: airport coords + Polymarket slug + METAR ICAO (Polymarket resolution stations) ─

CITIES: list[dict[str, Any]] = [
    # US — °F, NOAA grid available
    {"name": "NYC", "slug": "nyc", "lat": 40.7772, "lon": -73.8726, "station": "KLGA", "tz": "America/New_York", "unit": "F", "region": "us"},
    {"name": "Chicago", "slug": "chicago", "lat": 41.9742, "lon": -87.9073, "station": "KORD", "tz": "America/Chicago", "unit": "F", "region": "us"},
    {"name": "Miami", "slug": "miami", "lat": 25.7959, "lon": -80.2870, "station": "KMIA", "tz": "America/New_York", "unit": "F", "region": "us"},
    {"name": "Dallas", "slug": "dallas", "lat": 32.8471, "lon": -96.8518, "station": "KDAL", "tz": "America/Chicago", "unit": "F", "region": "us"},
    {"name": "Seattle", "slug": "seattle", "lat": 47.4502, "lon": -122.3088, "station": "KSEA", "tz": "America/Los_Angeles", "unit": "F", "region": "us"},
    {"name": "Atlanta", "slug": "atlanta", "lat": 33.6407, "lon": -84.4277, "station": "KATL", "tz": "America/New_York", "unit": "F", "region": "us"},
    # International — °C from Open-Meteo, converted to °F internally; Polymarket slugs match weatherbot-style cities
    {"name": "London", "slug": "london", "lat": 51.5048, "lon": 0.0495, "station": "EGLC", "tz": "Europe/London", "unit": "C", "region": "eu"},
    {"name": "Paris", "slug": "paris", "lat": 48.9962, "lon": 2.5979, "station": "LFPG", "tz": "Europe/Paris", "unit": "C", "region": "eu"},
    {"name": "Munich", "slug": "munich", "lat": 48.3537, "lon": 11.7750, "station": "EDDM", "tz": "Europe/Berlin", "unit": "C", "region": "eu"},
    {"name": "Ankara", "slug": "ankara", "lat": 40.1281, "lon": 32.9951, "station": "LTAC", "tz": "Europe/Istanbul", "unit": "C", "region": "eu"},
    {"name": "Seoul", "slug": "seoul", "lat": 37.4691, "lon": 126.4505, "station": "RKSI", "tz": "Asia/Seoul", "unit": "C", "region": "asia"},
    {"name": "Tokyo", "slug": "tokyo", "lat": 35.7647, "lon": 140.3864, "station": "RJTT", "tz": "Asia/Tokyo", "unit": "C", "region": "asia"},
    {"name": "Shanghai", "slug": "shanghai", "lat": 31.1443, "lon": 121.8083, "station": "ZSPD", "tz": "Asia/Shanghai", "unit": "C", "region": "asia"},
    {"name": "Singapore", "slug": "singapore", "lat": 1.3502, "lon": 103.9940, "station": "WSSS", "tz": "Asia/Singapore", "unit": "C", "region": "asia"},
    {"name": "Lucknow", "slug": "lucknow", "lat": 26.7606, "lon": 80.8893, "station": "VILK", "tz": "Asia/Kolkata", "unit": "C", "region": "asia"},
    {"name": "Tel Aviv", "slug": "tel-aviv", "lat": 32.0114, "lon": 34.8867, "station": "LLBG", "tz": "Asia/Jerusalem", "unit": "C", "region": "asia"},
    {"name": "Toronto", "slug": "toronto", "lat": 43.6772, "lon": -79.6306, "station": "CYYZ", "tz": "America/Toronto", "unit": "C", "region": "ca"},
    {"name": "Sao Paulo", "slug": "sao-paulo", "lat": -23.4356, "lon": -46.4731, "station": "SBGR", "tz": "America/Sao_Paulo", "unit": "C", "region": "sa"},
    {"name": "Buenos Aires", "slug": "buenos-aires", "lat": -34.8222, "lon": -58.5358, "station": "SAEZ", "tz": "America/Argentina/Buenos_Aires", "unit": "C", "region": "sa"},
    {"name": "Wellington", "slug": "wellington", "lat": -41.3272, "lon": 174.8052, "station": "NZWN", "tz": "Pacific/Auckland", "unit": "C", "region": "oc"},
]

CITY_BY_NAME = {c["name"]: c for c in CITIES}
CITY_BY_SLUG = {c["slug"]: c for c in CITIES}

MONTHS_SLUG = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]

NOAA_FALLBACK_URLS = {
    "NYC": "https://api.weather.gov/gridpoints/OKX/33,37/forecast/hourly",
    "Chicago": "https://api.weather.gov/gridpoints/LOT/74,73/forecast/hourly",
    "Miami": "https://api.weather.gov/gridpoints/MFL/110,50/forecast/hourly",
    "Dallas": "https://api.weather.gov/gridpoints/FWD/85,61/forecast/hourly",
    "Seattle": "https://api.weather.gov/gridpoints/SEW/124,68/forecast/hourly",
    "Atlanta": "https://api.weather.gov/gridpoints/FFC/51,88/forecast/hourly",
}

BUY_THRESHOLD = 0.15
SELL_THRESHOLD = 0.45
MIN_NOAA_PROB = 0.70
MIN_EDGE = float(os.environ.get("MIN_EDGE", "0.04"))
CACHE_TTL_SEC = 1800
NOAA_HEADERS = {"User-Agent": "OscarPolymarketBot/1.0"}

_forecast_cache: dict = {}
DAILY_FORECAST_CACHE: dict = {}
_OPENMETEO_CACHE: dict = {}
_REPO_DATA = Path(__file__).resolve().parents[2] / "data"
CALIBRATION_PATH = _REPO_DATA / "weather_calibration.json"
SNAPSHOT_LOG_PATH = _REPO_DATA / "weather_forecast_snapshots.json"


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
    bucket_low: float | None = None
    bucket_high: float | None = None
    target_date_iso: str | None = None
    entry_forecast_f: float | None = None
    forecast_source: str | None = None
    yes_ask: float | None = None
    spread: float | None = None
    volume: float | None = None


# ─── Math ─────────────────────────────────────────────────────────────────────

def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def prob_bucket_normal_f(mean_f: float, sigma: float, t_low: float, t_high: float) -> float:
    """P(daily max falls in [t_low, t_high] °F) with half-degree continuity correction."""
    s = max(sigma, 0.5)
    if t_low <= -900:
        return norm_cdf((t_high + 0.5 - mean_f) / s)
    if t_high >= 900:
        return 1.0 - norm_cdf((t_low - 0.5 - mean_f) / s)
    return norm_cdf((t_high + 0.5 - mean_f) / s) - norm_cdf((t_low - 0.5 - mean_f) / s)


def in_bucket_point(forecast: float, t_low: float, t_high: float) -> bool:
    """
    Point-in-bucket check aligned with prob_bucket_normal_f half-degree continuity (+/- 0.5°F).
    """
    cc = 0.5
    if t_low <= -900:
        return forecast <= t_high + cc
    if t_high >= 900:
        return forecast >= t_low - cc
    return (t_low - cc) <= forecast <= (t_high + cc)


def mean_f_inside_bucket_margin(mean_f: float, t_low: float, t_high: float, margin: float) -> bool:
    """Require blended mean at least `margin` °F inside the bucket before entering (avoids edge churn)."""
    if margin <= 0:
        return in_bucket_point(mean_f, t_low, t_high)
    if t_low <= -900:
        return mean_f <= t_high - margin
    if t_high >= 900:
        return mean_f >= t_low + margin
    inner_lo = t_low + margin
    inner_hi = t_high - margin
    if inner_lo > inner_hi:
        return False
    return inner_lo <= mean_f <= inner_hi


# ─── Calibration & snapshots ───────────────────────────────────────────────────

def _load_calibration() -> dict:
    try:
        if CALIBRATION_PATH.is_file():
            return json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.debug("calibration load: %s", e)
    return {}


def _normalize_forecast_source_for_cal(src: str | None) -> str | None:
    """Map snapshot/runtime source labels to calibration key suffixes (ecmwf, gfs, blend, metar)."""
    if not src:
        return None
    s = str(src).lower()
    if s in ("gfs", "gfs_metar_max"):
        return "gfs"
    if s == "ecmwf":
        return "ecmwf"
    if s == "metar":
        return "metar"
    if s.startswith("blend") or s == "noaa_daily":
        return "blend"
    return None


def get_sigma_for_city_source(city_name: str, source: str = "blend") -> float:
    """
    Calibrated sigma for bucket probabilities. Lookup order:
    1) {city}|{normalized_source} from `source` (e.g. gfs, ecmwf, blend)
    2) {city}|blend, {city}|ecmwf, {city}|gfs
    3) WEATHER_TYPICAL_ERROR_F
    """
    cal = _load_calibration()
    tried: list[str] = []
    norm = _normalize_forecast_source_for_cal(source)
    if norm:
        tried.append(f"{city_name}|{norm}")
    tried.extend([f"{city_name}|blend", f"{city_name}|ecmwf", f"{city_name}|gfs"])
    seen: set[str] = set()
    for key in tried:
        if key in seen:
            continue
        seen.add(key)
        if key in cal:
            return float(cal[key].get("sigma", 2.0))
    return float(os.environ.get("WEATHER_TYPICAL_ERROR_F", "3.5"))


def record_forecast_snapshot(city_name: str, date_iso: str, payload: dict) -> None:
    """Latest forecast snapshot per city+date for recalculate_probability / autoresearch."""
    try:
        _REPO_DATA.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if SNAPSHOT_LOG_PATH.is_file():
            data = json.loads(SNAPSHOT_LOG_PATH.read_text(encoding="utf-8"))
        key = f"{city_name}|{date_iso}"
        data[key] = {**payload, "updated_at": datetime.now(timezone.utc).isoformat()}
        SNAPSHOT_LOG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as e:
        logger.debug("snapshot write failed: %s", e)


def load_forecast_snapshot(city_name: str, date_iso: str) -> dict | None:
    try:
        if not SNAPSHOT_LOG_PATH.is_file():
            return None
        data = json.loads(SNAPSHOT_LOG_PATH.read_text(encoding="utf-8"))
        return data.get(f"{city_name}|{date_iso}")
    except (json.JSONDecodeError, OSError):
        return None


def update_calibration_from_resolutions() -> None:
    """
    If VISUAL_CROSSING_KEY is set, refine sigma from resolved weather trades in SQLite.
    """
    vc_key = os.environ.get("VISUAL_CROSSING_KEY", "").strip()
    if not vc_key:
        return
    try:
        from memory import TradeMemory

        mem = TradeMemory()
        rows = mem.conn.execute(
            """SELECT city, ts, resolved_outcome, claude_prob, bucket_type, question
               FROM trades WHERE resolved=1 AND strategy IN ('weather_noaa','weather')
               AND city IS NOT NULL AND city != '' ORDER BY ts DESC LIMIT 200"""
        ).fetchall()
    except Exception as e:
        logger.debug("calibration DB: %s", e)
        return

    # Keys like "NYC|blend", "NYC|ecmwf", "NYC|gfs" using forecast snapshot fields at resolution date.
    errors_by_cal_key: dict[str, list[float]] = {}

    def _accumulate(cal_key: str, predicted: float | None) -> None:
        if predicted is None:
            return
        err = abs(float(predicted) - float(actual))
        errors_by_cal_key.setdefault(cal_key, []).append(err)

    for city, ts, _ro, _cp, bucket_type, question in rows:
        if not city:
            continue
        c = CITY_BY_NAME.get(city)
        if not c:
            continue
        target_date = _parse_target_date_from_trade(question, bucket_type, ts)
        if not target_date:
            continue
        actual = fetch_visual_crossing_max_f(c["station"], target_date, vc_key)
        if actual is None:
            continue
        snap = load_forecast_snapshot(city, target_date)
        if not snap:
            continue
        pred_best = snap.get("best")
        if pred_best is None:
            continue
        _accumulate(f"{city}|blend", pred_best)
        _accumulate(f"{city}|ecmwf", snap.get("ecmwf"))
        _accumulate(f"{city}|gfs", snap.get("gfs"))

    cal = _load_calibration()
    updated = False
    ew = effective_weather()
    cal_min = int(ew.get("calibration_min_trades", 10))
    for cal_key, errs in errors_by_cal_key.items():
        if len(errs) < cal_min:
            continue
        mae = sum(errs) / len(errs)
        cal[cal_key] = {"sigma": round(mae, 3), "n": len(errs)}
        updated = True
    if updated:
        try:
            CALIBRATION_PATH.write_text(json.dumps(cal, indent=2), encoding="utf-8")
        except OSError:
            pass


def _parse_target_date_from_trade(question: str, bucket_type: str | None, ts: str) -> str | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", (question or "") + " " + (bucket_type or ""))
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return t.strftime("%Y-%m-%d")
    except ValueError:
        return None


def fetch_visual_crossing_max_f(station: str, date_iso: str, api_key: str) -> float | None:
    """Observed daily max at station (ICAO) for calibration."""
    url = (
        "https://weather.visualcrossing.com/VisualCrossingWebServices/rest/services/timeline"
        f"/{station}/{date_iso}/{date_iso}?unitGroup=us&key={api_key}"
        "&include=days&elements=tempmax"
    )
    try:
        r = requests.get(url, timeout=(5, 10))
        r.raise_for_status()
        days = r.json().get("days") or []
        if days and days[0].get("tempmax") is not None:
            return round(float(days[0]["tempmax"]), 1)
    except Exception as e:
        logger.debug("Visual Crossing %s %s: %s", station, date_iso, e)
    return None


# ─── Open-Meteo + METAR ──────────────────────────────────────────────────────

def get_metar_temp_f(station: str) -> float | None:
    try:
        url = f"https://aviationweather.gov/api/data/metar?ids={station}&format=json"
        r = requests.get(url, timeout=(5, 8))
        r.raise_for_status()
        data = r.json()
        if data and isinstance(data, list):
            temp_c = data[0].get("temp")
            if temp_c is not None:
                return round(float(temp_c) * 9.0 / 5.0 + 32.0, 1)
    except Exception as e:
        logger.debug("METAR %s: %s", station, e)
    return None


def _openmeteo_daily_max(
    lat: float,
    lon: float,
    tz: str,
    dates: set[str],
    model: str,
    temp_unit: str,
) -> dict[str, float]:
    if not dates:
        return {}
    cache_key = (round(lat, 4), round(lon, 4), model, temp_unit, tuple(sorted(dates)))
    now = time.time()
    hit = _OPENMETEO_CACHE.get(cache_key)
    if hit and now - hit["ts"] < 900:
        return {d: hit["data"][d] for d in dates if d in hit["data"]}

    start = min(dates)
    end = max(dates)
    out: dict[str, float] = {}
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            f"&daily=temperature_2m_max&temperature_unit={temp_unit}"
            f"&start_date={start}&end_date={end}&timezone={quote(tz, safe='')}"
            f"&models={model}"
        )
        if model == "ecmwf_ifs025":
            url += "&bias_correction=true"
        r = requests.get(url, timeout=(5, 12))
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            return {}
        for d, t in zip(data.get("daily", {}).get("time", []), data.get("daily", {}).get("temperature_2m_max", [])):
            if d in dates and t is not None:
                out[d] = round(float(t), 1)
    except Exception as e:
        logger.debug("Open-Meteo %s: %s", model, e)
    _OPENMETEO_CACHE[cache_key] = {"ts": now, "data": out}
    return out


def _to_fahrenheit_from_unit(val: float | None, unit: str) -> float | None:
    """Normalize Open-Meteo daily max to °F for snapshots and bucket math."""
    if val is None:
        return None
    if unit == "F":
        return round(float(val), 1)
    return round(float(val) * 9.0 / 5.0 + 32.0, 1)


def take_daily_max_snapshot(city: dict, dates: list[str]) -> dict[str, dict]:
    """
    Per date: ecmwf, gfs, optional METAR for today. All temperature fields stored in °F.
    """
    ds = set(dates)
    tz = city.get("tz") or "UTC"
    lat, lon = city["lat"], city["lon"]
    unit = city.get("unit", "F")
    temp_unit = "fahrenheit" if unit == "F" else "celsius"
    ecmwf_n = _openmeteo_daily_max(lat, lon, tz, ds, "ecmwf_ifs025", temp_unit)
    gfs_n = _openmeteo_daily_max(lat, lon, tz, ds, "gfs_seamless", temp_unit)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    metar_f = get_metar_temp_f(city["station"])

    snapshots: dict[str, dict] = {}
    for d in dates:
        e = _to_fahrenheit_from_unit(ecmwf_n.get(d), unit)
        g = _to_fahrenheit_from_unit(gfs_n.get(d), unit)
        snap: dict[str, Any] = {"ecmwf": e, "gfs": g, "metar": metar_f if d == today else None}
        if e is not None and g is not None:
            snap["best"] = g
            snap["best_source"] = "gfs"
        elif g is not None:
            snap["best"] = g
            snap["best_source"] = "gfs"
        elif e is not None:
            snap["best"] = e
            snap["best_source"] = "ecmwf"
        else:
            snap["best"] = None
            snap["best_source"] = None
        if d == today and metar_f is not None and snap["best"] is not None:
            snap["best"] = max(float(snap["best"]), float(metar_f))
            snap["best_source"] = "gfs_metar_max"
        elif d == today and metar_f is not None and snap["best"] is None:
            snap["best"] = float(metar_f)
            snap["best_source"] = "metar"
        snapshots[d] = snap
    return snapshots


# ─── NOAA (hourly + daily at airport grid) ────────────────────────────────────

def _noaa_grid_url(city: dict) -> Optional[str]:
    url = f"https://api.weather.gov/points/{city['lat']},{city['lon']}"
    try:
        r = requests.get(url, headers=NOAA_HEADERS, timeout=10)
        r.raise_for_status()
        return r.json()["properties"]["forecastHourly"]
    except Exception as e:
        logger.debug("NOAA dynamic lookup failed for %s: %s", city["name"], e)
    return NOAA_FALLBACK_URLS.get(city["name"])


def get_noaa_forecast(city: dict) -> Optional[NOAAForecast]:
    city_name = city["name"]
    if city.get("region") != "us":
        return None
    now = time.time()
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
        logger.warning("NOAA hourly fetch failed for %s: %s", city_name, e)
        return None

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
    predicted_low = min(temps)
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
    _forecast_cache[city_name] = {"data": forecast, "ts": now}
    return forecast


def get_noaa_daily_forecast(city: dict) -> list:
    city_name = city["name"]
    if city.get("region") != "us":
        return []
    now = time.time()
    cached = DAILY_FORECAST_CACHE.get(city_name)
    if cached and (now - cached["ts"]) < 3600:
        return cached["data"]
    try:
        r = requests.get(
            f"https://api.weather.gov/points/{city['lat']},{city['lon']}",
            headers=NOAA_HEADERS,
            timeout=10,
        )
        r.raise_for_status()
        forecast_url = r.json()["properties"]["forecast"]
        r2 = requests.get(forecast_url, headers=NOAA_HEADERS, timeout=10)
        r2.raise_for_status()
        periods = r2.json()["properties"]["periods"]
        DAILY_FORECAST_CACHE[city_name] = {"data": periods, "ts": now}
        return periods
    except Exception as e:
        logger.warning("NOAA daily fetch failed for %s: %s", city_name, e)
        return []


def blended_mean_for_date(date_iso: str, om: dict, periods: list) -> dict[str, Any]:
    """
    Same blended daily high + source label as scan_weather_markets_advanced (Open-Meteo best + NOAA daily).
    om: snapshot entry from take_daily_max_snapshot(city, [date_iso])[date_iso].
    """
    target_date = datetime.strptime(date_iso, "%Y-%m-%d").date()
    day_name = target_date.strftime("%A")
    raw = om.get("best")
    raw_best = float(raw) if raw is not None else None
    mean_f: float | None = raw_best
    src = str(om.get("best_source") or "none")
    noaa_period = next(
        (p for p in periods if day_name in p.get("name", "") and "Night" not in p.get("name", "")),
        None,
    )
    noaa_f: float | None = None
    if noaa_period is not None:
        try:
            noaa_f = float(noaa_period["temperature"])
        except (TypeError, ValueError):
            noaa_f = None
    if noaa_period and noaa_f is not None and mean_f is None:
        mean_f = noaa_f
        src = "noaa_daily"
    elif noaa_period and noaa_f is not None and mean_f is not None:
        mean_f = (float(mean_f) + noaa_f) / 2.0
        src = f"blend_{src}_noaa"
    return {
        "mean_f": mean_f,
        "src": src,
        "raw_openmeteo_best_f": raw_best,
        "noaa_daily_f": noaa_f,
    }


# ─── Question parsing (unified) ──────────────────────────────────────────────

def _bucket_bounds_celsius_to_fahrenheit(t_low: float, t_high: float) -> tuple[float, float]:
    """Convert parsed °C bucket bounds to °F for prob_bucket_normal_f."""
    if t_low <= -900:
        return -999.0, round(t_high * 9.0 / 5.0 + 32.0, 3)
    if t_high >= 900:
        return round(t_low * 9.0 / 5.0 + 32.0, 3), 999.0
    return round(t_low * 9.0 / 5.0 + 32.0, 3), round(t_high * 9.0 / 5.0 + 32.0, 3)


def parse_temp_range(question: str) -> Optional[tuple[float, float]]:
    """Between X–Y°F/°C, or below / or higher tails. Celsius is converted to °F."""
    if not question:
        return None
    num = r"(-?\d+(?:\.\d+)?)"
    if re.search(r"or below", question, re.IGNORECASE):
        m = re.search(num + r"[°]?\s*[Ff]\s*or below", question, re.IGNORECASE)
        if m:
            return (-999.0, float(m.group(1)))
        m = re.search(num + r"[°]?\s*[Cc]\s*or below", question, re.IGNORECASE)
        if m:
            return _bucket_bounds_celsius_to_fahrenheit(-999.0, float(m.group(1)))
    if re.search(r"or higher", question, re.IGNORECASE):
        m = re.search(num + r"[°]?\s*[Ff]\s*or higher", question, re.IGNORECASE)
        if m:
            return (float(m.group(1)), 999.0)
        m = re.search(num + r"[°]?\s*[Cc]\s*or higher", question, re.IGNORECASE)
        if m:
            return _bucket_bounds_celsius_to_fahrenheit(float(m.group(1)), 999.0)
    m = re.search(
        r"between\s+" + num + r"\s*[-–]\s*" + num + r"[°]?\s*[Ff]",
        question,
        re.IGNORECASE,
    )
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = re.search(
        r"between\s+" + num + r"\s*[-–]\s*" + num + r"[°]?\s*[Cc]",
        question,
        re.IGNORECASE,
    )
    if m:
        return _bucket_bounds_celsius_to_fahrenheit(float(m.group(1)), float(m.group(2)))
    m = re.search(r"be\s+" + num + r"[°]?\s*[Ff]\s+on", question, re.IGNORECASE)
    if m:
        v = float(m.group(1))
        return (v, v)
    m = re.search(r"be\s+" + num + r"[°]?\s*[Cc]\s+on", question, re.IGNORECASE)
    if m:
        vf, _ = _bucket_bounds_celsius_to_fahrenheit(float(m.group(1)), float(m.group(1)))
        return (vf, vf)
    return None


def parse_weather_market(question: str) -> Optional[dict]:
    """
    City + either threshold (above/below) or bucket range from parse_temp_range.
    """
    q = question.lower()
    city_map = {
        "nyc": "NYC",
        "new york": "NYC",
        "chicago": "Chicago",
        "miami": "Miami",
        "dallas": "Dallas",
        "seattle": "Seattle",
        "atlanta": "Atlanta",
        "london": "London",
        "paris": "Paris",
        "munich": "Munich",
        "ankara": "Ankara",
        "seoul": "Seoul",
        "tokyo": "Tokyo",
        "shanghai": "Shanghai",
        "singapore": "Singapore",
        "lucknow": "Lucknow",
        "tel aviv": "Tel Aviv",
        "tel-aviv": "Tel Aviv",
        "toronto": "Toronto",
        "sao paulo": "Sao Paulo",
        "são paulo": "Sao Paulo",
        "buenos aires": "Buenos Aires",
        "wellington": "Wellington",
    }
    city_match = None
    for key, canonical in city_map.items():
        if key in q:
            city_match = canonical
            break

    if not city_match:
        return None

    rng = parse_temp_range(question)
    if rng:
        t_low, t_high = rng
        return {"city": city_match, "kind": "bucket", "t_low": t_low, "t_high": t_high}

    match = re.search(r"(\d+\.?\d*)\s*°?\s*f", q)
    if match:
        threshold_f = float(match.group(1))
    else:
        match = re.search(r"(\d+\.?\d*)\s*°?\s*c", q)
        if not match:
            return None
        threshold_f = round(float(match.group(1)) * 9.0 / 5.0 + 32.0, 3)
    above = any(w in q for w in ["above", "exceed", "over", "reach", "high", "hit"])
    below = any(w in q for w in ["below", "under", "low"])
    if not above and not below:
        return None
    return {"city": city_match, "kind": "threshold", "threshold_f": threshold_f, "above": above}


# ─── Execution filters ────────────────────────────────────────────────────────

def hours_until_resolution(end_date_str: str | None) -> float:
    if not end_date_str:
        return 999.0
    try:
        end = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
        return max(0.0, (end - datetime.now(timezone.utc)).total_seconds() / 3600.0)
    except ValueError:
        return 999.0


def gamma_yes_bid_ask(market: dict) -> tuple[float, float, float]:
    """Returns (bid, ask, spread) for YES; falls back to single price → spread 0."""
    try:
        raw = market.get("outcomePrices")
        if isinstance(raw, str):
            prices = json.loads(raw)
        else:
            prices = raw or [0.5, 0.5]
        bid = float(prices[0])
        if len(prices) > 1:
            p1 = float(prices[1])
            if abs(bid + p1 - 1.0) < 0.02:
                ask = bid
            else:
                ask = p1
        else:
            ask = bid
        spread = max(0.0, ask - bid)
        return bid, ask, spread
    except (TypeError, ValueError, json.JSONDecodeError):
        return 0.5, 0.5, 0.0


def weather_passes_filters(
    *,
    yes_ask: float,
    spread: float,
    volume: float | None,
    hours_left: float,
    ew: dict,
) -> bool:
    lo = float(ew.get("min_yes_price", 0.0))
    if yes_ask < lo or yes_ask >= float(ew["max_yes_price"]):
        return False
    if spread > float(ew["max_slippage"]):
        return False
    min_vol = float(ew["min_volume"])
    if volume is None or volume < min_vol:
        return False
    # hours_left == 999 means unknown end time — skip window check
    if hours_left < 998.5:
        lo = float(ew["min_hours_to_resolution"])
        hi = float(ew["max_hours_to_resolution"])
        if hours_left < lo or hours_left > hi:
            return False
    return True


def weather_filter_failure_reason(
    *,
    yes_ask: float,
    spread: float,
    volume: float | None,
    hours_left: float,
    ew: dict,
) -> str | None:
    """If market fails weather_passes_filters, return human-readable reason; else None."""
    lo = float(ew.get("min_yes_price", 0.0))
    if yes_ask < lo or yes_ask >= float(ew["max_yes_price"]):
        return f"yes_ask {yes_ask:.3f} not in [{lo}, {ew['max_yes_price']})"
    if spread > float(ew["max_slippage"]):
        return f"spread {spread:.4f} > max_slippage {ew['max_slippage']}"
    min_vol = float(ew["min_volume"])
    if volume is None or volume < min_vol:
        return f"volume {volume} < min_volume {min_vol}"
    if hours_left < 998.5:
        lo = float(ew["min_hours_to_resolution"])
        hi = float(ew["max_hours_to_resolution"])
        if hours_left < lo or hours_left > hi:
            return f"hours_to_resolution {hours_left:.1f} outside [{lo}, {hi}]"
    return None


def resolution_window_only_ok(hours_left: float, ew: dict) -> bool:
    if hours_left >= 998.5:
        return True
    lo = float(ew["min_hours_to_resolution"])
    hi = float(ew["max_hours_to_resolution"])
    return lo <= hours_left <= hi


# ─── Sizing ──────────────────────────────────────────────────────────────────

def calculate_weather_trade(noaa_prob: float, market_price: float, bankroll: float) -> dict:
    er = effective_risk()
    kelly_frac = er["kelly_fraction"]
    ev = noaa_prob * (1 - market_price) - (1 - noaa_prob) * market_price
    if market_price <= 0 or market_price >= 1:
        return {"ev": ev, "kelly_f": 0, "bet_size": 0}
    b = (1 - market_price) / market_price
    raw_kelly = (noaa_prob * b - (1 - noaa_prob)) / b
    kelly_f = max(raw_kelly, 0) * kelly_frac
    bet_size = bankroll * kelly_f
    cap = er.get("max_single_position_usd", 50.0)
    bet_size = min(bet_size, float(cap))
    ew = effective_weather()
    micro_th = float(ew.get("micro_price_threshold", 0.10))
    micro_mult = float(ew.get("micro_price_stake_mult", 0.50))
    if market_price > 0 and market_price < micro_th:
        bet_size = bet_size * micro_mult
        bet_size = min(bet_size, float(cap))
    return {
        "ev": round(ev, 4),
        "kelly_f": round(kelly_f, 4),
        "bet_size": round(bet_size, 2),
    }


def noaa_prob_for_threshold(forecast: NOAAForecast, threshold_f: float, above: bool) -> float:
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


# ─── Gamma events ─────────────────────────────────────────────────────────────

def gamma_date_slug(d: datetime) -> str:
    return f"{MONTHS_SLUG[d.month - 1]}-{d.day}-{d.year}"


def get_weather_event_for_date(city_slug: str, d: datetime) -> dict | None:
    slug = f"highest-temperature-in-{city_slug}-on-{gamma_date_slug(d)}"
    try:
        r = requests.get(
            "https://gamma-api.polymarket.com/events",
            params={"slug": slug},
            headers={"User-Agent": "oscar-bot"},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
        if data and isinstance(data, list) and len(data) > 0:
            return data[0]
    except Exception as e:
        logger.debug("Gamma event %s: %s", slug, e)
    return None


def get_weather_markets_for_date(city_slug: str, date_str: str) -> list:
    """date_str: e.g. march-22-2026 (Polymarket slug segment)."""
    slug = f"highest-temperature-in-{city_slug}-on-{date_str}"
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
        logger.debug("No weather market for %s: %s", slug, e)
    return []


# ─── Deterministic bucket signals + optional Claude ──────────────────────────

def analyze_weather_buckets_python(
    city_name: str,
    date_label: str,
    mean_f: float,
    sigma: float,
    buckets: list[dict],
    *,
    audit_fn=None,
) -> list[dict]:
    trades = []
    ew = effective_weather()
    min_model_prob = float(ew.get("min_bucket_model_prob", 0.03))
    margin = float(ew.get("forecast_entry_margin_f", 0.0))
    for b in buckets:
        q = b.get("question") or ""
        cid = b.get("cid") or ""
        rng = parse_temp_range(q)
        if not rng:
            continue
        t_low, t_high = rng
        if margin > 0 and not mean_f_inside_bucket_margin(float(mean_f), t_low, t_high, margin):
            if audit_fn:
                audit_fn(
                    q,
                    cid,
                    "SKIP",
                    f"Forecast {mean_f:.1f}F not inside inner bucket (margin {margin}F) for [{t_low},{t_high}]",
                    meta={"city": city_name},
                )
            continue
        p = prob_bucket_normal_f(mean_f, sigma, t_low, t_high)
        if p < min_model_prob:
            if audit_fn:
                audit_fn(q, cid, "SKIP",
                    f"Model prob {p:.3f} < {min_model_prob} (forecast {mean_f:.1f}F, bucket [{t_low},{t_high}])",
                    model_prob=p, meta={"city": city_name})
            continue
        ask = float(b.get("yes_ask", b.get("yes_price", 0)))
        edge = p - ask
        min_edge = effective_min_edge_for_ask(ask, ew)
        if edge < min_edge:
            if audit_fn:
                audit_fn(q, cid, "SKIP",
                    f"Edge {edge:.3f} < min {min_edge} (model={p:.3f} vs market={ask:.3f})",
                    edge=edge, model_prob=p, market_prob=ask,
                    meta={"city": city_name})
            continue
        trades.append({
            "bucket": q,
            "noaa_prob": round(p, 4),
            "market_price": ask,
            "edge": round(edge, 4),
        })
    trades.sort(key=lambda x: x["edge"], reverse=True)
    return trades


def analyze_weather_with_claude(city: str, date: str, noaa_high_f: float, buckets: list, client, typical_error_f: float) -> list:
    payload = {
        "market_type": "weather_temperature_bucket",
        "city": city,
        "date": date,
        "noaa_forecast": {
            "high_f": noaa_high_f,
            "condition": "Sunny",
            "confidence": "high",
            "days_ahead": 3,
            "typical_error_f": typical_error_f,
        },
        "market_buckets": [{"bucket": b.get("question", "")[:80], "yes_price": b.get("yes_ask", b.get("yes_price"))} for b in buckets],
        "task": (
            f"Using a normal distribution centered at the NOAA forecast with std={typical_error_f}F, "
            "calculate the true probability for each bucket. "
            "Find buckets where edge (noaa_prob - market_price) > 0.10. "
            'Return JSON only: {"trades": [{"bucket": str, "action": "BUY", '
            '"edge": float, "noaa_prob": float, "market_price": float}]}'
        ),
    }
    try:
        _prompt_path = os.path.join(os.path.dirname(__file__), "system_prompt.txt")
        system_prompt = open(_prompt_path, encoding="utf-8").read()
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=800,
            system=system_prompt,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        raw = response.content[0].text.strip()
        if "```" in raw:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                raw = m.group(0)
        result = json.loads(raw)
        return result.get("trades", [])
    except Exception as e:
        logger.warning("Claude weather analysis failed: %s", e)
        return []


def scan_weather_markets(
    markets: list,
    bankroll: float,
    *,
    scan_ts: str | None = None,
    memory=None,
) -> list:
    signals = []
    ew = effective_weather()
    forecasts: dict[str, NOAAForecast] = {}
    for city in CITIES:
        fc = get_noaa_forecast(city)
        if fc:
            forecasts[fc.city] = fc
            logger.info(
                "NOAA %s: high=%sF low=%sF conf=%s",
                fc.city,
                fc.predicted_high_f,
                fc.predicted_low_f,
                fc.confidence,
            )

    def _audit(
        market: dict,
        question: str,
        decision: str,
        reason: str,
        *,
        edge=None,
        model_prob=None,
        market_prob=None,
        bet_size=None,
        meta=None,
    ) -> None:
        if memory is None or not scan_ts:
            return
        memory.log_decision(
            scan_ts=scan_ts,
            strategy="weather_noaa",
            market_id=market.get("condition_id") or "",
            question=question[:500],
            decision=decision,
            reason=reason,
            edge=edge,
            model_prob=model_prob,
            market_prob=market_prob,
            bet_size=bet_size,
            meta=meta,
        )

    if not forecasts:
        logger.warning("No NOAA forecasts — skipping weather scan")
        _audit({}, "", "SKIP", "No NOAA forecasts available for configured cities")
        return []

    for market in markets:
        question = market.get("question", "")
        vol = market.get("volume")
        try:
            vol_f = float(vol) if vol is not None else None
        except (TypeError, ValueError):
            vol_f = None

        bid, ask, spread = gamma_yes_bid_ask(market)
        try:
            yes_c = float(market["tokens"][0]["price"])
        except Exception:
            yes_c = ask
        yes_ask = max(ask, yes_c)
        hours_left = hours_until_resolution(market.get("endDate") or market.get("end_date_iso"))

        parsed = parse_weather_market(question)
        if not parsed:
            _audit(market, question, "SKIP", "Unparseable weather question (not a known city/bucket format)")
            continue

        wf = weather_filter_failure_reason(
            yes_ask=yes_ask,
            spread=spread,
            volume=vol_f,
            hours_left=hours_left,
            ew=ew,
        )
        if wf:
            _audit(
                market,
                question,
                "SKIP",
                wf,
                market_prob=yes_ask,
                meta={"spread": spread, "hours_left": hours_left, "volume": vol_f},
            )
            continue

        fc = forecasts.get(parsed["city"])
        if not fc or fc.confidence == "low":
            _audit(
                market,
                question,
                "SKIP",
                f"No NOAA forecast or low confidence for city {parsed.get('city')}",
                market_prob=yes_ask,
            )
            continue

        sigma = get_sigma_for_city_source(parsed["city"], "blend")

        if parsed["kind"] == "threshold":
            noaa_prob = noaa_prob_for_threshold(fc, parsed["threshold_f"], parsed["above"])
            if noaa_prob < MIN_NOAA_PROB:
                _audit(
                    market,
                    question,
                    "SKIP",
                    f"NOAA prob {noaa_prob:.3f} < MIN_NOAA_PROB {MIN_NOAA_PROB} (threshold market)",
                    model_prob=noaa_prob,
                    market_prob=yes_ask,
                )
                continue
            if yes_ask >= BUY_THRESHOLD:
                _audit(
                    market,
                    question,
                    "SKIP",
                    f"yes_ask {yes_ask:.3f} >= BUY_THRESHOLD {BUY_THRESHOLD}",
                    model_prob=noaa_prob,
                    market_prob=yes_ask,
                )
                continue
        else:
            t_low, t_high = parsed["t_low"], parsed["t_high"]
            margin_fb = float(ew.get("forecast_entry_margin_f", 0.0))
            if margin_fb > 0 and not mean_f_inside_bucket_margin(float(fc.predicted_high_f), t_low, t_high, margin_fb):
                _audit(
                    market,
                    question,
                    "SKIP",
                    f"Forecast high {fc.predicted_high_f}F outside inner bucket (margin {margin_fb}F) for [{t_low},{t_high}]",
                    market_prob=yes_ask,
                    meta={"forecast_f": fc.predicted_high_f, "t_low": t_low, "t_high": t_high},
                )
                continue
            noaa_prob = prob_bucket_normal_f(fc.predicted_high_f, sigma, t_low, t_high)
            if noaa_prob < MIN_NOAA_PROB:
                _audit(
                    market,
                    question,
                    "SKIP",
                    f"NOAA bucket prob {noaa_prob:.3f} < MIN_NOAA_PROB {MIN_NOAA_PROB}",
                    model_prob=noaa_prob,
                    market_prob=yes_ask,
                )
                continue
            if yes_ask >= float(ew.get("max_yes_price", 0.45)):
                _audit(
                    market,
                    question,
                    "SKIP",
                    f"yes_ask {yes_ask:.3f} >= max_yes_price {ew.get('max_yes_price', 0.45)}",
                    model_prob=noaa_prob,
                    market_prob=yes_ask,
                )
                continue

        edge = noaa_prob - yes_ask
        min_edge_req = effective_min_edge_for_ask(yes_ask, ew)
        if edge < min_edge_req:
            _audit(
                market,
                question,
                "SKIP",
                f"Edge {edge:.3f} < min {min_edge_req} (tiered by yes_ask)",
                edge=edge,
                model_prob=noaa_prob,
                market_prob=yes_ask,
            )
            continue
        math = calculate_weather_trade(noaa_prob, yes_ask, bankroll)
        min_e = min_edge_req
        if math["ev"] < min_e or math["bet_size"] < 2.0:
            _audit(
                market,
                question,
                "SKIP",
                f"EV {math['ev']:.4f} < min_e {min_e} or bet_size {math['bet_size']:.2f} < $2",
                edge=edge,
                model_prob=noaa_prob,
                market_prob=yes_ask,
                bet_size=math["bet_size"],
            )
            continue

        market_id = market.get("condition_id", "")
        logger.info("WEATHER SIGNAL: BUY_YES | edge=%.3f | %s", edge, question[:60])
        _audit(
            market,
            question,
            "SIGNAL",
            f"BUY_YES edge={edge:.3f} NOAA={noaa_prob:.3f} vs mkt={yes_ask:.3f}",
            edge=edge,
            model_prob=noaa_prob,
            market_prob=yes_ask,
            bet_size=math["bet_size"],
            meta={
                "city": parsed["city"],
                "kind": parsed["kind"],
                "forecast_f": fc.predicted_high_f,
                "sigma": sigma,
            },
        )

        bl = parsed.get("t_low") if parsed["kind"] == "bucket" else None
        bh = parsed.get("t_high") if parsed["kind"] == "bucket" else None
        signals.append(
            WeatherSignal(
                city=parsed["city"],
                market_question=question,
                market_id=market_id,
                noaa_prob=noaa_prob,
                market_price=yes_ask,
                edge=round(edge, 3),
                ev_per_dollar=math["ev"],
                kelly_fraction=math["kelly_f"],
                bet_size=math["bet_size"],
                direction="BUY_YES",
                reason=f"NOAA {fc.predicted_high_f}F vs market {yes_ask:.0%}",
                bucket_low=bl,
                bucket_high=bh,
                target_date_iso=fc.target_date,
                entry_forecast_f=fc.predicted_high_f,
                forecast_source="noaa_hourly",
                yes_ask=yes_ask,
                spread=spread,
                volume=vol_f,
            )
        )

    signals.sort(key=lambda s: s.ev_per_dollar, reverse=True)
    return signals[:3]


def scan_weather_markets_advanced(
    poly_client,
    claude_client,
    bankroll: float,
    *,
    scan_ts: str | None = None,
    memory=None,
) -> list:
    signals: list[WeatherSignal] = []
    today = datetime.now()
    ew = effective_weather()
    use_claude = bool(ew.get("use_claude_buckets")) and claude_client is not None
    typical_error_f = float(os.environ.get("WEATHER_TYPICAL_ERROR_F", "3.5"))

    def _audit(question, cid, decision, reason, *, edge=None, model_prob=None, market_prob=None, bet_size=None, meta=None):
        if memory is None or not scan_ts:
            return
        memory.log_decision(
            scan_ts=scan_ts,
            strategy="weather_noaa",
            market_id=cid or "",
            question=(question or "")[:500],
            decision=decision,
            reason=reason,
            edge=edge,
            model_prob=model_prob,
            market_prob=market_prob,
            bet_size=bet_size,
            meta=meta,
        )

    for city in CITIES:
        city_name = city["name"]
        slug = city["slug"]

        date_list = [(today + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 5)]
        daily_snaps = take_daily_max_snapshot(city, date_list)

        periods = get_noaa_daily_forecast(city)

        for days_ahead in range(1, 4):
            target_date = today + timedelta(days=days_ahead)
            date_iso = target_date.strftime("%Y-%m-%d")
            date_slug = gamma_date_slug(target_date)
            date_label = target_date.strftime("%B %d")

            event = get_weather_event_for_date(slug, target_date)
            end_date = (event or {}).get("endDate")
            hours_left = hours_until_resolution(end_date)
            if not resolution_window_only_ok(hours_left, ew):
                _audit(
                    f"{city_name} {date_label}",
                    "",
                    "SKIP",
                    f"Resolution window: {hours_left:.1f}h not in allowed range",
                    meta={"city": city_name, "date": date_iso},
                )
                continue

            om = daily_snaps.get(date_iso, {})
            blend = blended_mean_for_date(date_iso, om, periods)
            mean_f = blend["mean_f"]
            src = blend["src"]

            if mean_f is None:
                _audit(
                    f"{city_name} {date_label}",
                    "",
                    "SKIP",
                    "No forecast mean available (Open-Meteo + NOAA both missing)",
                    meta={"city": city_name, "date": date_iso},
                )
                continue

            sigma = get_sigma_for_city_source(city_name, str(src or "blend"))

            record_forecast_snapshot(
                city_name,
                date_iso,
                {
                    "best": float(mean_f),
                    "best_source": src,
                    "ecmwf": om.get("ecmwf"),
                    "gfs": om.get("gfs"),
                    "sigma": sigma,
                },
            )

            markets = get_weather_markets_for_date(slug, date_slug)
            if not markets:
                _audit(
                    f"{city_name} {date_label}",
                    "",
                    "SKIP",
                    f"No Gamma markets found for {slug} {date_slug}",
                    meta={"city": city_name, "date": date_iso, "mean_f": float(mean_f)},
                )
                continue

            buckets = []
            market_map: dict[str, dict] = {}

            for m in markets:
                cid = m.get("conditionId") or m.get("condition_id")
                q_m = m.get("question", "")
                if not cid:
                    continue
                g_bid, g_ask, g_spread = gamma_yes_bid_ask(m)
                vol_raw = m.get("volume", 0)
                try:
                    vol_f = float(vol_raw)
                except (TypeError, ValueError):
                    vol_f = 0.0

                try:
                    data = poly_client.get_market(cid)
                    tokens = data.get("tokens", [])
                    yes_mid = float(tokens[0].get("price", 0)) if tokens else 0
                except Exception:
                    _audit(q_m, cid, "SKIP", "CLOB get_market failed (API error)", meta={"city": city_name})
                    continue

                yes_ask = max(g_ask, yes_mid)
                spread = max(g_spread, abs(yes_ask - g_bid)) if g_bid else g_spread

                wf = weather_filter_failure_reason(
                    yes_ask=yes_ask,
                    spread=spread,
                    volume=vol_f,
                    hours_left=hours_left,
                    ew=ew,
                )
                if wf:
                    _audit(
                        q_m,
                        cid,
                        "SKIP",
                        wf,
                        market_prob=yes_ask,
                        meta={"city": city_name, "spread": spread, "volume": vol_f},
                    )
                    continue

                if yes_ask <= 0:
                    _audit(q_m, cid, "SKIP", f"yes_ask={yes_ask} <= 0", meta={"city": city_name})
                    continue

                rec = {
                    "question": q_m,
                    "yes_ask": yes_ask,
                    "yes_price": yes_ask,
                    "cid": cid,
                    "volume": vol_f,
                    "spread": spread,
                }
                buckets.append(rec)
                market_map[q_m] = rec

            if not buckets:
                continue

            logger.info(
                "Weather %s %s: mean=%sF (%s) buckets=%s",
                city_name,
                date_label,
                mean_f,
                src,
                len(buckets),
            )

            trades = analyze_weather_buckets_python(city_name, date_label, float(mean_f), sigma, buckets, audit_fn=_audit)
            if use_claude:
                cl_trades = analyze_weather_with_claude(
                    city_name, date_label, float(mean_f), buckets, claude_client, typical_error_f
                )
                seen = {t.get("bucket") for t in trades}
                for ct in cl_trades:
                    bk = ct.get("bucket", "")
                    if bk and bk not in seen:
                        trades.append(ct)

            for trade in trades:
                bucket_key = trade.get("bucket", "")
                mkt_data = market_map.get(bucket_key)
                if not mkt_data:
                    for qk, md in market_map.items():
                        if bucket_key and bucket_key in qk:
                            mkt_data = md
                            break
                if not mkt_data:
                    _audit(bucket_key, "", "SKIP", "No market_map match for analyzed bucket", meta={"city": city_name, "trade_bucket": bucket_key})
                    continue

                noaa_prob = float(trade.get("noaa_prob", 0))
                yes_price = float(trade.get("market_price", mkt_data["yes_ask"]))
                math_result = calculate_weather_trade(noaa_prob, yes_price, bankroll)
                min_e = effective_min_edge_for_ask(yes_price, ew)
                if math_result["ev"] < min_e or math_result["bet_size"] < 2.0:
                    _audit(
                        bucket_key,
                        mkt_data.get("cid") or "",
                        "SKIP",
                        f"EV {math_result['ev']:.4f} < min {min_e} or bet ${math_result['bet_size']:.2f} < $2",
                        edge=noaa_prob - yes_price,
                        model_prob=noaa_prob,
                        market_prob=yes_price,
                        bet_size=math_result["bet_size"],
                        meta={"city": city_name},
                    )
                    continue

                rng = parse_temp_range(bucket_key)
                bl, bh = (rng[0], rng[1]) if rng else (None, None)

                edge_v = round(float(trade.get("edge", 0)), 3)
                _audit(
                    bucket_key,
                    mkt_data.get("cid") or "",
                    "SIGNAL",
                    f"BUY_YES edge={edge_v:.3f} model={noaa_prob:.3f} mkt={yes_price:.3f} bet=${math_result['bet_size']:.2f}",
                    edge=edge_v,
                    model_prob=noaa_prob,
                    market_prob=yes_price,
                    bet_size=math_result["bet_size"],
                    meta={"city": city_name, "mean_f": float(mean_f), "src": src, "sigma": sigma},
                )

                signals.append(
                    WeatherSignal(
                        city=city_name,
                        market_question=bucket_key[:200],
                        market_id=mkt_data["cid"],
                        noaa_prob=noaa_prob,
                        market_price=yes_price,
                        edge=edge_v,
                        ev_per_dollar=math_result["ev"],
                        kelly_fraction=math_result["kelly_f"],
                        bet_size=math_result["bet_size"],
                        direction="BUY_YES",
                        reason=f"{mean_f}F ({src}), model {noaa_prob:.0%} vs {yes_price:.0%}",
                        bucket_low=bl,
                        bucket_high=bh,
                        target_date_iso=date_iso,
                        entry_forecast_f=float(mean_f),
                        forecast_source=str(src),
                        yes_ask=yes_price,
                        spread=mkt_data.get("spread"),
                        volume=mkt_data.get("volume"),
                    )
                )

    signals.sort(key=lambda s: s.ev_per_dollar, reverse=True)
    return signals[:5]


# ─── Exits (take profit, hard stop, trailing, forecast shift) ───────────────

def _parse_weather_meta(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _weather_stop_price(entry_price: float) -> float:
    """Initial stop: pct-based; for cheap YES (<= stop_tier_entry_max) use max(pct, entry-pts) so stop is not pinned at ~0."""
    ew = effective_weather()
    sp = float(ew.get("stop_loss_pct", 0.20))
    pts = float(ew.get("stop_abs_min_points", 0.03))
    tier_max = float(ew.get("stop_tier_entry_max", 0.10))
    pct_stop = entry_price * (1.0 - sp)
    if entry_price <= 0:
        return 0.0
    if entry_price <= tier_max:
        abs_floor = max(entry_price - pts, 0.0)
        return round(max(pct_stop, abs_floor), 4)
    return round(pct_stop, 4)


def _default_weather_meta(entry_price: float) -> dict:
    return {
        "stop_price": _weather_stop_price(entry_price),
        "trailing_armed": False,
        "entry_price": entry_price,
    }


def _take_profit_price_threshold(ew: dict, hours_left: float) -> float | None:
    """
    Price at or above which we exit for take-profit. None = do not exit on high price alone
    (used when time-based TP is on and we are close to resolution).
    """
    if not ew.get("time_based_take_profit_enabled"):
        return float(ew.get("flat_sell_threshold", SELL_THRESHOLD))
    hold_below = float(ew.get("tp_hold_to_resolution_below_hours", 24.0))
    mid_hi = float(ew.get("tp_mid_band_hours_hi", 48.0))
    if hours_left < hold_below:
        return None
    if hours_left < mid_hi:
        return float(ew.get("tp_mid_take_profit_price", 0.85))
    return float(ew.get("tp_far_take_profit_price", 0.75))


def check_weather_exits(
    open_positions: list,
    poly_client,
    skip_cids: set[str] | None = None,
) -> list:
    exits = []
    ew = effective_weather()
    trail_arm = float(ew.get("trail_arm_pct", 0.20))
    shift_buf = float(ew.get("forecast_shift_buffer_f", 2.0))
    skip = skip_cids or set()

    try:
        from memory import TradeMemory

        mem = TradeMemory()
    except Exception:
        mem = None

    blend_cache: dict[tuple[str, str], dict[str, Any]] = {}

    for pos in open_positions:
        strat = (pos.get("strategy") or "").lower()
        if strat not in ("weather", "weather_noaa"):
            continue
        cid = pos.get("condition_id") or pos.get("market_id")
        if not cid:
            continue
        if str(cid) in skip:
            continue
        try:
            market = poly_client.get_market(cid)
            tokens = market.get("tokens", [{}])
            current_price = float(tokens[0].get("price", 0))
        except Exception:
            continue

        entry = float(pos.get("entry_price") or 0)
        meta = _parse_weather_meta(pos.get("weather_meta"))
        if not meta.get("stop_price") and entry > 0:
            meta = {**_default_weather_meta(entry), **meta}
        stop_price = float(meta.get("stop_price", _weather_stop_price(entry) if entry > 0 else 0.0))

        end_str = market.get("end_date_iso") or market.get("endDate")
        hours_left = hours_until_resolution(end_str)
        tp_thr = _take_profit_price_threshold(ew, hours_left)
        if tp_thr is not None and current_price >= tp_thr:
            exits.append({
                **pos,
                "current_price": current_price,
                "reason": (
                    f"Target hit: {current_price:.2f} >= {tp_thr} "
                    f"({hours_left:.0f}h to resolution)"
                ),
            })
            continue

        min_pts = float(ew.get("trail_arm_min_points", 0.03))
        arm_threshold = max(entry * (1.0 + trail_arm), entry + min_pts) if entry > 0 else 0.0
        if entry > 0 and current_price >= arm_threshold and stop_price < entry:
            new_stop = max(entry, current_price * (1.0 - trail_arm))
            meta["stop_price"] = round(new_stop, 4)
            meta["trailing_armed"] = True
            if mem and pos.get("order_id"):
                mem.update_weather_meta(str(pos["order_id"]), json.dumps(meta))
        elif meta.get("trailing_armed") and current_price > 0:
            new_trail = current_price * (1.0 - trail_arm)
            if new_trail > stop_price:
                meta["stop_price"] = round(new_trail, 4)
                stop_price = meta["stop_price"]
                if mem and pos.get("order_id"):
                    mem.update_weather_meta(str(pos["order_id"]), json.dumps(meta))

        if entry <= 0.05 and current_price <= 0.005:
            exits.append({**pos, "current_price": current_price, "reason": "Stop-loss: near zero"})
            continue

        if current_price <= stop_price:
            label = "trailing_stop" if meta.get("trailing_armed") else "stop_loss"
            exits.append({
                **pos,
                "current_price": current_price,
                "reason": f"{label}: {current_price:.3f} <= {stop_price:.3f}",
            })
            continue

        city = pos.get("city")
        t_iso = meta.get("target_date_iso")
        bl, bh = meta.get("bucket_low"), meta.get("bucket_high")
        fc_now = meta.get("entry_forecast_f")

        if city and t_iso and bl is not None and bh is not None and fc_now is not None:
            c = CITY_BY_NAME.get(city)
            if c:
                cache_key = (str(city), str(t_iso))
                if cache_key not in blend_cache:
                    snaps = take_daily_max_snapshot(c, [str(t_iso)])
                    om = snaps.get(str(t_iso), {})
                    periods = get_noaa_daily_forecast(c)
                    blend_cache[cache_key] = blended_mean_for_date(str(t_iso), om, periods)
                bd = blend_cache[cache_key]
                new_fc = bd.get("mean_f")
                raw_om = bd.get("raw_openmeteo_best_f")
                noaa_d = bd.get("noaa_daily_f")
                if new_fc is not None:
                    new_fc = float(new_fc)
                    if not in_bucket_point(new_fc, float(bl), float(bh)):
                        if abs(new_fc - float(fc_now)) >= shift_buf:
                            only_uw = bool(ew.get("forecast_shift_only_if_underwater", True))
                            if only_uw and entry > 0 and current_price >= entry - 1e-9:
                                logger.debug(
                                    "WEATHER skip forecast_shift exit (mark not underwater): entry=%.4f current=%.4f cid=%s",
                                    entry,
                                    current_price,
                                    str(cid)[:16],
                                )
                                continue
                            raw_s = f"{raw_om:.1f}F" if raw_om is not None else "n/a"
                            noaa_s = f"{noaa_d:.1f}F" if noaa_d is not None else "n/a"
                            reason = (
                                f"Forecast shift: blend {new_fc:.1f}F (open-meteo {raw_s} NOAA {noaa_s}) vs "
                                f"entry {float(fc_now):.1f}F, outside [{bl},{bh}]"
                            )
                            logger.info(
                                "WEATHER_EXIT forecast_shift cid=%s blend=%.2f open_meteo=%s noaa_daily=%s entry=%.2f bucket=[%s,%s]",
                                str(cid)[:20],
                                new_fc,
                                raw_om,
                                noaa_d,
                                float(fc_now),
                                bl,
                                bh,
                            )
                            exits.append({**pos, "current_price": current_price, "reason": reason})

    return exits


def build_weather_meta(signal: WeatherSignal) -> str:
    entry = float(signal.market_price)
    meta = {
        "stop_price": _weather_stop_price(entry),
        "trailing_armed": False,
        "entry_price": entry,
        "bucket_low": signal.bucket_low,
        "bucket_high": signal.bucket_high,
        "target_date_iso": signal.target_date_iso,
        "entry_forecast_f": signal.entry_forecast_f,
        "forecast_source": signal.forecast_source,
    }
    return json.dumps(meta)


# ─── Telegram ────────────────────────────────────────────────────────────────

def format_weather_signal(signal: WeatherSignal) -> str:
    return (
        f"🌤 Weather Signal\n"
        f"{signal.city} — {signal.market_question[:60]}\n\n"
        f"NOAA prob:    {signal.noaa_prob:.0%}\n"
        f"Market price: {signal.market_price:.0%}\n"
        f"Edge:         +{signal.edge:.0%}\n"
        f"EV/dollar:    ${signal.ev_per_dollar:.3f}\n"
        f"Kelly:        {signal.kelly_fraction:.1%}\n"
        f"Bet size:     ${signal.bet_size:.2f}\n"
        f"Signal:       {signal.direction}\n\n"
        f"{signal.reason}"
    )


def recalculate_probability(
    city: str,
    bucket_type: str | None,
    forecast_date_iso: str,
    claude_client,
) -> float | None:
    """
    Recompute P(YES) for a bucket using the last stored snapshot mean and current WEATHER_TYPICAL_ERROR_F / calibration sigma.
    """
    snap = load_forecast_snapshot(city, forecast_date_iso)
    if not snap or snap.get("best") is None:
        return None
    text = bucket_type or ""
    rng = parse_temp_range(text)
    if not rng:
        return None
    t_low, t_high = rng
    sigma = float(snap.get("sigma") or get_sigma_for_city_source(city, "blend"))
    mean_f = float(snap["best"])
    return round(prob_bucket_normal_f(mean_f, sigma, t_low, t_high), 4)


# ─── Maintenance hook (call periodically from scanner) ────────────────────────

def maybe_refresh_weather_calibration() -> None:
    """No-op if VISUAL_CROSSING_KEY missing; else updates weather_calibration.json."""
    update_calibration_from_resolutions()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for c in CITIES:
        fc = get_noaa_forecast(c)
        print(c["name"], fc.predicted_high_f if fc else "fail")
