"""Open-Meteo forecast lookup for a stadium + game date/time. No API key needed."""

from __future__ import annotations

import time
from datetime import datetime

import requests

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# The player warmer rebuilds every slate page every few minutes, and each page
# asks for its game's weather. Open-Meteo allows 10,000 calls a day per IP
# (shared with everything else on the network), so each game's forecast,
# or failure, is kept for CACHE_SECONDS.
CACHE_SECONDS = 3600
_cache: dict[tuple, tuple[float, dict | None, str | None]] = {}  # key -> (fetched_at, data, error)


def get_game_weather(lat: float, lon: float, game_date: str, game_time_local: str | None, roof: str) -> dict:
    """game_date: 'YYYY-MM-DD'. game_time_local: 'HH:MM' (24h) or None.
    Returns None-safe dict; if roof is a dome/closed retractable, weather
    doesn't matter for gameplay and we say so instead of guessing."""
    if roof in ("fixed_dome", "closed"):
        return {"roof": roof, "forecast_available": False, "note": "Fixed dome -- weather is not a game factor."}

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m,precipitation_probability,wind_speed_10m,wind_gusts_10m",
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "timezone": "auto",
        "start_date": game_date,
        "end_date": game_date,
    }
    key = (round(lat, 3), round(lon, 3), game_date)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        data, last_err = hit[1], hit[2]
    else:
        data, last_err = _fetch(params)
        _cache[key] = (time.time(), data, last_err)
    if data is None:
        return {"roof": roof, "forecast_available": False, "error": last_err}

    hourly = data.get("hourly", {})
    times = hourly.get("time", [])
    if not times:
        return {"roof": roof, "forecast_available": False, "note": "No forecast data returned."}

    target_hour = f"{game_date}T{(game_time_local or '13:00')[:5]}"
    idx = _closest_index(times, target_hour)

    result = {
        "roof": roof,
        "forecast_available": True,
        "time": times[idx],
        "temperature_f": hourly.get("temperature_2m", [None])[idx],
        "precipitation_probability_pct": hourly.get("precipitation_probability", [None])[idx],
        "wind_speed_mph": hourly.get("wind_speed_10m", [None])[idx],
        "wind_gusts_mph": hourly.get("wind_gusts_10m", [None])[idx],
    }
    if roof == "retractable":
        result["note"] = "Retractable roof -- may be closed regardless of forecast."
    return result


def _fetch(params: dict) -> tuple[dict | None, str | None]:
    """(json, None) or (None, error). Retries transient failures, but not a
    429: Open-Meteo's limits are per day, so retrying only burns more calls."""
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(OPEN_METEO_URL, params=params, timeout=10)
            resp.raise_for_status()
            return resp.json(), None
        except Exception as e:
            last_err = str(e)
            if getattr(getattr(e, "response", None), "status_code", None) == 429:
                break
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    return None, last_err


def _closest_index(times: list[str], target: str) -> int:
    try:
        target_dt = datetime.fromisoformat(target)
    except ValueError:
        return 0
    best_i, best_diff = 0, None
    for i, t in enumerate(times):
        try:
            dt = datetime.fromisoformat(t)
        except ValueError:
            continue
        diff = abs((dt - target_dt).total_seconds())
        if best_diff is None or diff < best_diff:
            best_diff, best_i = diff, i
    return best_i
