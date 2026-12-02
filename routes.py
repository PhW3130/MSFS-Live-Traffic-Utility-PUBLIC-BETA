"""Flight route lookup (adsbdb) and airport proximity helpers."""

import math
import os
import time

import requests

from app_logging import ErrorStateTracker, log_action, response_debug_payload

API_USER_AGENT = "MyExtremeFlightTracker/1.0"
ROUTE_API = "https://api.adsbdb.com/v0/callsign/{callsign}"
ROUTE_CACHE_TTL_SEC = 900
_ROUTE_ERRORS = ErrorStateTracker()

AIRPORT_RADIUS_KM = float(os.environ.get("MSFS_AIRPORT_RADIUS_KM", "8"))


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


class RouteCache:
    def __init__(self):
        self._cache = {}

    def get(self, callsign):
        call = (callsign or "").strip().upper()
        if not call:
            return None

        cached = self._cache.get(call)
        if cached and (time.time() - cached[1]) < ROUTE_CACHE_TTL_SEC:
            return cached[0]

        route = _fetch_route(call)
        self._cache[call] = (route, time.time())
        return route


def _fetch_route(callsign):
    call = callsign.strip().upper()
    url = ROUTE_API.format(callsign=requests.utils.quote(call))
    response = None
    try:
        response = requests.get(
            url,
            headers={"User-Agent": API_USER_AGENT, "Accept": "application/json"},
            timeout=8,
        )
        status_code = getattr(response, "status_code", 200)
        if status_code >= 300:
            raise RuntimeError(f"route API returned HTTP {status_code}")
        data = response.json()
        if not isinstance(data, dict) or "response" not in data:
            raise ValueError("route API response is missing the 'response' object")
        route_data = data.get("response")
        if route_data is None:
            _ROUTE_ERRORS.record_recovery(
                call, "route.lookup_recovered", callsign=call,
                status_code=status_code, route_found=False,
            )
            return None
        if not isinstance(route_data, dict):
            raise ValueError("route API 'response' is not an object")
        fr = route_data.get("flightroute")
        if fr is None:
            _ROUTE_ERRORS.record_recovery(
                call, "route.lookup_recovered", callsign=call,
                status_code=status_code, route_found=False,
            )
            return None
        if not isinstance(fr, dict):
            raise ValueError("route API 'flightroute' is not an object")
        origin = fr.get("origin") or {}
        dest = fr.get("destination") or {}
        if not isinstance(origin, dict) or not isinstance(dest, dict):
            raise ValueError("route API origin/destination is not an object")
        o_icao = (origin.get("icao_code") or "").upper()
        d_icao = (dest.get("icao_code") or "").upper()
        if not o_icao or not d_icao:
            raise ValueError("route API response is missing origin/destination ICAO")
        _ROUTE_ERRORS.record_recovery(
            call, "route.lookup_recovered", callsign=call,
            status_code=status_code, route_found=True,
        )
        return {
            "origin_icao": o_icao,
            "dest_icao": d_icao,
            "origin_lat": origin.get("latitude"),
            "origin_lon": origin.get("longitude"),
            "dest_lat": dest.get("latitude"),
            "dest_lon": dest.get("longitude"),
            "origin_name": origin.get("name"),
            "dest_name": dest.get("name"),
        }
    except Exception as exc:
        response_for_log = getattr(exc, "response", None)
        if response_for_log is None:
            response_for_log = response
        _ROUTE_ERRORS.record_failure(
            call, "route.lookup_failed", exc, callsign=call,
            response=response_debug_payload(response_for_log),
        )
        return None


def _explicit_ground_flag(info):
    """Return a provider's explicit ground flag, or None when unavailable."""
    if not isinstance(info, dict) or info.get("on_ground") is None:
        return None
    value = info.get("on_ground")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "ground"}:
        return True
    if text in {"0", "false", "no", "off", "airborne", "air"}:
        return False
    return None


def is_explicitly_on_ground(info):
    """True only for an explicit ADS-B/OpenSky ground flag."""
    ground_flag = _explicit_ground_flag(info)
    if ground_flag is not None:
        return ground_flag
    altitude = info.get("alt_baro") if isinstance(info, dict) else None
    return isinstance(altitude, str) and altitude.strip().lower() == "ground"


def is_on_ground(info, alt_threshold=1500, gs_threshold=40):
    """On ground: explicit flag first, then the altitude/speed fallback."""
    ground_flag = _explicit_ground_flag(info)
    if ground_flag is not None:
        return ground_flag
    alt_baro = info.get("alt_baro") if isinstance(info, dict) else None
    if isinstance(alt_baro, str) and alt_baro.strip().lower() == "ground":
        return True
    try:
        gs = float(info.get("gs") or 0)
    except (AttributeError, TypeError, ValueError, OverflowError):
        gs = 0.0
    alt = info.get("alt_geom") or info.get("alt_baro")
    try:
        alt_f = float(alt or 0)
    except (TypeError, ValueError, OverflowError):
        alt_f = 0.0
    return gs < gs_threshold and alt_f < alt_threshold


def airport_near(lat, lon, apt_lat, apt_lon, radius_km=AIRPORT_RADIUS_KM):
    if lat is None or lon is None or apt_lat is None or apt_lon is None:
        return False
    return haversine_km(lat, lon, apt_lat, apt_lon) <= radius_km


def classify_airport_relation(info, route, player_lat, player_lon, player_airport_icao):
    """'departing', 'arriving', 'away' or 'unknown'."""
    if not route or player_lat is None or player_lon is None:
        return "unknown"

    o_icao = route["origin_icao"]
    d_icao = route["dest_icao"]
    player_icao = (player_airport_icao or "").upper()

    origin_at_player = airport_near(
        player_lat, player_lon, route.get("origin_lat"), route.get("origin_lon")
    ) or (player_icao and o_icao == player_icao)

    dest_at_player = airport_near(
        player_lat, player_lon, route.get("dest_lat"), route.get("dest_lon")
    ) or (player_icao and d_icao == player_icao)

    ac_lat, ac_lon = info.get("lat"), info.get("lon")
    near_ac_origin = airport_near(ac_lat, ac_lon, route.get("origin_lat"), route.get("origin_lon"))
    near_ac_dest = airport_near(ac_lat, ac_lon, route.get("dest_lat"), route.get("dest_lon"))

    if not is_on_ground(info):
        return "away"

    if dest_at_player and near_ac_dest:
        return "arriving"

    if origin_at_player and near_ac_origin:
        if not player_icao or o_icao == player_icao:
            return "departing"

    return "away"
