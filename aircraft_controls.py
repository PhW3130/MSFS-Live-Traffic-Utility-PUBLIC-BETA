"""Die geteilten Admin-Schalter, die der PHP-Proxy veröffentlicht."""

import math
import re
import time

import requests

import traffic_core

CONTROL_SYNC_INTERVAL_SEC = 10.0
CONTROL_HTTP_TIMEOUT_SEC = 6.0
CLEAR_COMMAND_TTL_SEC = 120.0
_HEX_RE = re.compile(r"^[A-F0-9]{1,16}$")


def normalize_aircraft_hex(value):
    """Return a normalized ICAO-hex key, or an empty string if invalid."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    value = str(value).strip().upper()
    return value if _HEX_RE.fullmatch(value) else ""


def normalize_aircraft_hexes(values):
    """Normalize a list from settings or server; a single value is accepted too."""
    if isinstance(values, (str, int)) and not isinstance(values, bool):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        return []
    return sorted({hex_code for value in values
                   if (hex_code := normalize_aircraft_hex(value))})


def _nonnegative_int(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
        if not math.isfinite(number) or number < 0 or not number.is_integer():
            return default
        return int(number)
    except (TypeError, ValueError, OverflowError):
        return default


def normalize_control_state(payload):
    """Check the small JSON document from the proxy. It is untrusted."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    return {
        "revision": _nonnegative_int(payload.get("revision")),
        "ignored_hex": normalize_aircraft_hexes(payload.get("ignored_hex")),
        "clear_generation": _nonnegative_int(payload.get("clear_generation")),
        "clear_issued_at": _nonnegative_int(payload.get("clear_issued_at")),
        "server_now": _nonnegative_int(
            payload.get("now", payload.get("server_now"))
        ),
    }


def clear_command_is_recent(state, max_age=CLEAR_COMMAND_TTL_SEC):
    """Only apply a global clear command while it is fresh on the proxy clock."""
    if not isinstance(state, dict):
        return False
    issued = _nonnegative_int(state.get("clear_issued_at"))
    server_now = _nonnegative_int(state.get("server_now"))
    if issued <= 0 or server_now <= 0:
        return False
    age = server_now - issued
    return -10 <= age <= max(0.0, float(max_age))


def fetch_global_control_state(requester=None):
    """Fetch the global ignore list and the current clear generation.

    The read response holds no credentials or client data; writes stay on the
    token-protected admin console.
    """
    preferences = traffic_core.proxy_preferences()
    url = str(preferences.get("url") or "").strip().rstrip("/")
    if not preferences.get("enabled", True) or not url:
        return None

    endpoint = url + ("&" if "?" in url else "?") + "action=controls"
    headers = {"Accept": "application/json", "User-Agent": "LTU-Desktop/1"}
    token = str(preferences.get("token") or "").strip()
    if token:
        headers["X-LTU-Token"] = token
    requester = requester or requests
    response = requester.get(endpoint, headers=headers, timeout=CONTROL_HTTP_TIMEOUT_SEC)
    response.raise_for_status()
    state = normalize_control_state(response.json())
    if state is None:
        raise ValueError("proxy returned an invalid shared-controls response")
    return state
