"""Read-only access to FlightMesh GateSync reservations.

GateSync is owned by FlightMesh. This module only opens the JSON file for
reading; it never creates, updates, or removes the file or its directory.
"""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading


GATE_SYNC_PATH_ENV = "FLIGHTMESH_GATESYNC_PATH"
GATE_SYNC_RELATIVE_PATH = Path("FlightMesh") / "GateSync" / "gates.json"
ACTIVE_GATE_STATUSES = frozenset({"reserved", "occupied"})
MAX_GATE_SYNC_FILE_BYTES = 4 * 1024 * 1024
DEFAULT_GATE_MATCH_RADIUS_M = 75.0

_UNSET = object()


def default_gate_sync_path():
    """Return FlightMesh's per-user GateSync path without creating anything."""
    override = os.environ.get(GATE_SYNC_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / GATE_SYNC_RELATIVE_PATH

    return Path.home() / "AppData" / "Local" / GATE_SYNC_RELATIVE_PATH


def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _expiration_time(value):
    """Parse an ISO timestamp; unknown expiry is treated as no expiry."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _distance_meters(lat_a, lon_a, lat_b, lon_b):
    earth_radius_m = 6_371_000.0
    phi_a = math.radians(lat_a)
    phi_b = math.radians(lat_b)
    delta_phi = math.radians(lat_b - lat_a)
    delta_lambda = math.radians(lon_b - lon_a)
    haversine = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi_a) * math.cos(phi_b)
        * math.sin(delta_lambda / 2.0) ** 2
    )
    return 2.0 * earth_radius_m * math.asin(math.sqrt(min(1.0, haversine)))


class GateSyncReader:
    """Cache and expose active GateSync gates from a read-only JSON file."""

    def __init__(self, path=None, clock=None):
        self.path = Path(path).expanduser() if path is not None else default_gate_sync_path()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._file_signature = _UNSET
        self._gates = ()
        self._last_error = None

    @property
    def last_error(self):
        """The last read/parse error, if any; a valid cached snapshot is retained."""
        with self._lock:
            return self._last_error

    def snapshot(self):
        """Return active reserved/occupied gates as JSON-safe dictionaries."""
        self._reload_if_changed()
        now = _as_utc(self._clock())
        with self._lock:
            return [
                dict(gate)
                for gate, expires_at in self._gates
                if expires_at is None or expires_at > now
            ]

    def gates_for_airport(self, airport_icao):
        code = self._normalize_icao(airport_icao)
        if not code:
            return []
        return [gate for gate in self.snapshot() if gate["icao"] == code]

    def has_active_gates(self, airport_icao):
        return bool(self.gates_for_airport(airport_icao))

    def nearby_gate(self, latitude, longitude, airport_icao=None,
                    radius_m=DEFAULT_GATE_MATCH_RADIUS_M):
        """Find the closest active gate within ``radius_m``, if there is one."""
        try:
            latitude = float(latitude)
            longitude = float(longitude)
            radius_m = float(radius_m)
        except (TypeError, ValueError, OverflowError):
            return None
        if (not math.isfinite(latitude) or not math.isfinite(longitude)
                or not -90.0 <= latitude <= 90.0
                or not -180.0 <= longitude <= 180.0
                or not math.isfinite(radius_m) or radius_m < 0.0):
            return None

        airport_code = self._normalize_icao(airport_icao)
        candidates = self.gates_for_airport(airport_code) if airport_code else self.snapshot()
        nearest = None
        nearest_distance = radius_m
        for gate in candidates:
            distance = _distance_meters(
                latitude, longitude, gate["lat"], gate["lon"]
            )
            if distance <= nearest_distance:
                nearest = gate
                nearest_distance = distance
        return nearest

    def _reload_if_changed(self):
        try:
            file_stat = self.path.stat()
        except FileNotFoundError:
            with self._lock:
                self._file_signature = None
                self._last_error = None
            return
        except OSError as exc:
            with self._lock:
                self._last_error = str(exc)
            return

        signature = (
            file_stat.st_mtime_ns,
            file_stat.st_size,
            getattr(file_stat, "st_ino", None),
        )
        with self._lock:
            if signature == self._file_signature:
                return
            if file_stat.st_size > MAX_GATE_SYNC_FILE_BYTES:
                self._last_error = "GateSync file is larger than the configured size limit"
                return

            try:
                with self.path.open("r", encoding="utf-8-sig") as source:
                    data = json.load(source)
                gates = self._parse_gates(data)
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
                self._last_error = str(exc)
                return

            self._gates = tuple(gates)
            self._file_signature = signature
            self._last_error = None

    @classmethod
    def _parse_gates(cls, data):
        if not isinstance(data, dict):
            raise ValueError("GateSync JSON root must be an object")
        airports = data.get("airports", [])
        if not isinstance(airports, list):
            raise ValueError("GateSync 'airports' must be a list")

        parsed = []
        for airport in airports:
            if not isinstance(airport, dict):
                continue
            icao = cls._normalize_icao(airport.get("icao"))
            gates = airport.get("gates", [])
            if not icao or not isinstance(gates, list):
                continue

            for index, item in enumerate(gates, start=1):
                gate = cls._parse_gate(icao, item, index)
                if gate is not None:
                    parsed.append(gate)
        return parsed

    @classmethod
    def _parse_gate(cls, icao, item, index):
        if not isinstance(item, dict):
            return None
        status = str(item.get("status") or "").strip().lower()
        if status not in ACTIVE_GATE_STATUSES:
            return None

        latitude = _finite_number(item.get("lat"))
        longitude = _finite_number(item.get("lon"))
        if (latitude is None or longitude is None
                or not -90.0 <= latitude <= 90.0
                or not -180.0 <= longitude <= 180.0):
            return None

        identifier = cls._clean_text(item.get("id"))
        name = cls._clean_text(item.get("name"))
        identifier = identifier or name or f"gate-{index}"
        name = name or identifier
        height_ft = _finite_number(item.get("height_ft"))
        expires_at = _expiration_time(item.get("expires_at"))

        marker = {
            "key": f"{icao}:{identifier}",
            "icao": icao,
            "id": identifier,
            "name": name,
            "lat": latitude,
            "lon": longitude,
            "height_ft": height_ft,
            "status": status,
            "expires_at": (expires_at.isoformat().replace("+00:00", "Z")
                            if expires_at is not None else None),
        }
        return marker, expires_at

    @staticmethod
    def _clean_text(value):
        if value is None:
            return ""
        return str(value).strip()[:120]

    @staticmethod
    def _normalize_icao(value):
        code = str(value or "").strip().upper()
        return code if re.fullmatch(r"[A-Z0-9]{3,8}", code) else ""
