"""SimConnect-Anbindung: Spielerposition und AI-Traffic im Sim.

Kümmert sich um Spawn (EX1 oder legacy, auch parkende Flugzeuge),
Positions-Updates und Despawn. Qt kennt das Modul nicht – die GUI startet den
Worker als Thread und zeigt nur den Verbindungsstatus.
"""

import ctypes
import math
import os
import queue
import re
import time
import threading
from ctypes import cast, POINTER, pointer, sizeof, c_char_p, byref

from app_logging import ErrorStateTracker, log_action
from gate_sync import DEFAULT_GATE_MATCH_RADIUS_M, GateSyncReader
from ctypes.wintypes import HANDLE, DWORD
from ctypes import c_long

try:
    from ctypes.wintypes import HRESULT
except ImportError:
    HRESULT = c_long

SIMCONNECT_AVAILABLE = False
SIMCONNECT_IMPORT_ERROR = ""
try:
    from SimConnect import *
    from SimConnect.Enum import (
        SIMCONNECT_RECV_ID,
        SIMCONNECT_RECV_ASSIGNED_OBJECT_ID,
        SIMCONNECT_RECV_EXCEPTION,
        SIMCONNECT_RECV_SIMOBJECT_DATA,
        SIMCONNECT_DATA_INITPOSITION,
        SIMCONNECT_DATATYPE,
        SIMCONNECT_DATA_REQUEST_FLAG,
        SIMCONNECT_PERIOD,
        SIMCONNECT_EXCEPTION,
    )
    from SimConnect.Constants import (
        SIMCONNECT_UNUSED,
        INITPOSITION_AIRSPEED_CRUISE,
    )
    SIMCONNECT_AVAILABLE = True
except Exception as _sc_err:  # pragma: no cover - platformabhängig
    SIMCONNECT_IMPORT_ERROR = str(_sc_err)

from model_map import get_model_resolver
from routes import (
    RouteCache,
    is_on_ground,
    is_explicitly_on_ground,
    classify_airport_relation,
    airport_near,
    AIRPORT_RADIUS_KM,
)
from msfs_scenery import LocalTaxiwayIndex
from traffic_core import parse_adsb, fetch_adsb_traffic

APP_DIR = os.path.dirname(os.path.abspath(__file__))
BUNDLED_SIMCONNECT_DLL = os.path.join(APP_DIR, "SimConnect.dll")

# Keep the default inside the established reliable SimConnect AI range.
# Larger radii remain configurable for users willing to trade reliability.
DEFAULT_SPAWN_RADIUS_KM = 35.0
AI_TRAFFIC_QUERY_RADIUS_KM = 80
SPAWN_CENTER_STALL_SEC = 10 * 60
# Ignore small SimConnect coordinate jitter while parked; 100 m counts as movement.
SPAWN_CENTER_MOVEMENT_THRESHOLD_KM = 0.1
MAX_SPAWN_DISTANCE_KM = float(os.environ.get(
    "MSFS_SPAWN_RADIUS_KM", str(DEFAULT_SPAWN_RADIUS_KM)
))
MAX_ACTIVE_AI = int(os.environ.get("MSFS_MAX_AI_AIRCRAFT", "25"))
SPAWN_SETTLE_SEC = float(os.environ.get("MSFS_SPAWN_SETTLE_SEC", "0.35"))
PLAYER_AIRPORT_ICAO = os.environ.get("MSFS_AIRPORT_ICAO", "").strip().upper()
PARKED_DEPART_GS = float(os.environ.get("MSFS_PARKED_DEPART_GS", "25"))
MAX_PARKED_WAIT_SEC = float(os.environ.get("MSFS_MAX_PARKED_WAIT_SEC", "900"))
MAX_PARKED_FILLERS = max(0, int(os.environ.get("MSFS_MAX_PARKED_FILLERS", "50")))
AI_PREDICTION_MIN_ALT_FT = 1000.0
AI_PREDICTION_MAX_SEC = 120.0
AI_MAX_GROUND_SPEED_KT = 1200.0
AI_MAX_AIRSPEED_KT = 850.0
AI_POSITION_SMOOTHING_SEC = 0.7
AI_REACQUIRE_SMOOTHING_SEC = 2.5
AI_DATA_STALE_SEC = 2.0
AI_DEPARTURE_CLIMB_RATE_FPM = 1800.0
AI_TRANSPONDER_REASSERT_SEC = 30.0
AI_MAX_TURN_RATE_DEG_SEC = 3.0
AI_MAX_BANK_DEG = 25.0
AI_MAX_PITCH_DEG = 12.0
AI_MAX_VERTICAL_RATE_FPM = 6000.0
AI_MAX_UPDATE_DT_SEC = 2.0
ARRIVAL_TAXIWAY_DWELL_SEC = max(1.0, float(os.environ.get(
    "MSFS_ARRIVAL_TAXIWAY_DWELL_SEC", "5"
)))
ARRIVAL_SCENERY_WAIT_SEC = max(0.0, float(os.environ.get(
    "MSFS_ARRIVAL_SCENERY_WAIT_SEC", "45"
)))
ARRIVAL_GROUND_QUERY_TIMEOUT_SEC = 1.0
ARRIVAL_GROUND_QUERY_RETRIES = 3
ARRIVAL_GROUND_ALTITUDE_MIN_FT = -2000.0
ARRIVAL_GROUND_ALTITUDE_MAX_FT = 30000.0
ARRIVAL_GROUND_POSITION_TOLERANCE_KM = 0.1
ARRIVAL_TAXIWAY_MOVE_RETRIES = 3
ARRIVAL_TAXIWAY_REMOVE_RETRIES = 5
DEFAULT_PARKED_FILLER_MODEL = "FSLTL_A20N_ZZZZ"
PARKED_FILLER_MODEL_OVERRIDE = os.environ.get("MSFS_PARKED_FILLER_MODEL", "").strip()
PARKED_FILLER_MODEL = PARKED_FILLER_MODEL_OVERRIDE or DEFAULT_PARKED_FILLER_MODEL
# TRANSPONDER STATE:1 uses 4 for altitude-reporting (Mode C/ALT).
AI_TRANSPONDER_STATE_ALTITUDE = 4

CREATE_OBJECT_FAILED = (
    int(SIMCONNECT_EXCEPTION.SIMCONNECT_EXCEPTION_CREATE_OBJECT_FAILED)
    if SIMCONNECT_AVAILABLE else None
)


def _validated_coordinates(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("latitude/longitude are not numeric") from exc
    if (not math.isfinite(lat) or not math.isfinite(lon)
            or not -90.0 <= lat <= 90.0 or not -180.0 <= lon <= 180.0):
        raise ValueError(f"latitude/longitude out of range: {lat!r}, {lon!r}")
    return lat, lon


def _haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1 = _validated_coordinates(lat1, lon1)
    lat2, lon2 = _validated_coordinates(lat2, lon2)
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))


def _clamp_near_player(lat, lon, plat, plon, max_km=None):
    lat, lon = _validated_coordinates(lat, lon)
    plat, plon = _validated_coordinates(plat, plon)
    if max_km is None:
        max_km = MAX_SPAWN_DISTANCE_KM
    try:
        max_km = float(max_km)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("spawn radius must be a finite non-negative distance") from exc
    if not math.isfinite(max_km) or max_km < 0:
        raise ValueError("spawn radius must be a finite non-negative distance")
    dist = _haversine_km(plat, plon, lat, lon)
    if dist <= max_km or dist <= 0:
        return lat, lon

    # Interpolate along the great-circle bearing, not linearly in degrees.
    # Linear longitude interpolation can jump almost around the planet when
    # the player and target straddle the antimeridian.
    phi1, lam1 = math.radians(plat), math.radians(plon)
    phi2, lam2 = math.radians(lat), math.radians(lon)
    delta_lon = lam2 - lam1
    bearing = math.atan2(
        math.sin(delta_lon) * math.cos(phi2),
        math.cos(phi1) * math.sin(phi2)
        - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lon),
    )
    angular_distance = max_km / 6371.0
    phi3 = math.asin(
        math.sin(phi1) * math.cos(angular_distance)
        + math.cos(phi1) * math.sin(angular_distance) * math.cos(bearing)
    )
    lam3 = lam1 + math.atan2(
        math.sin(bearing) * math.sin(angular_distance) * math.cos(phi1),
        math.cos(angular_distance) - math.sin(phi1) * math.sin(phi3),
    )
    return math.degrees(phi3), (math.degrees(lam3) + 540.0) % 360.0 - 180.0


def _normalize_aircraft_hex(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ""
    code = str(value).strip().upper()
    return code if re.fullmatch(r"[A-F0-9]{1,16}", code) else ""


def _sanitize_tail(callsign, registration=None):
    raw = (registration or callsign or "N12345").strip().upper()
    cleaned = "".join(c for c in raw if c.isalnum())
    return (cleaned or "N12345")[:12]


def _numeric_alt(alt):
    if alt is None or alt == "ground":
        return 0.0
    try:
        value = float(alt)
        return value if math.isfinite(value) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _finite_float(value, default=None):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _position_sample_time(info, now=None):
    """Map an absolute source timestamp or reported age onto the local monotonic clock."""
    now = time.monotonic() if now is None else now
    position_timestamp = _finite_float(info.get("time_position"))
    if position_timestamp is not None and position_timestamp > 0.0:
        position_age = max(0.0, time.time() - position_timestamp)
    else:
        position_age = _finite_float(info.get("seen_pos"))
    return now - max(0.0, position_age) if position_age is not None else now


def _sample_signature(info):
    """Fields that distinguish a new position report from a repeated cached row."""
    return tuple(info.get(key) for key in (
        "lat", "lon", "alt_baro", "alt_geom", "gs", "track", "baro_rate",
        "seen_pos", "time_position", "messages",
    ))


def _project_position(lat, lon, track_deg, speed_kt, elapsed_sec):
    """Great-circle dead reckoning from a ground track and ground speed."""
    lat, lon = _validated_coordinates(lat, lon)
    track_deg = _finite_float(track_deg)
    speed_kt = _finite_float(speed_kt)
    elapsed_sec = _finite_float(elapsed_sec)
    if (track_deg is None or speed_kt is None or elapsed_sec is None
            or not 0.0 < speed_kt <= AI_MAX_GROUND_SPEED_KT or elapsed_sec < 0.0):
        return None
    if elapsed_sec == 0.0:
        return lat, lon

    distance_km = speed_kt * 1.852 * elapsed_sec / 3600.0
    angular_distance = distance_km / 6371.0088
    bearing = math.radians(track_deg % 360.0)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    sin_lat2 = (math.sin(lat1) * math.cos(angular_distance)
                + math.cos(lat1) * math.sin(angular_distance) * math.cos(bearing))
    lat2 = math.asin(max(-1.0, min(1.0, sin_lat2)))
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular_distance) * math.cos(lat1),
        math.cos(angular_distance) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0


def _interpolate_position(lat1, lon1, lat2, lon2, fraction):
    """Interpolate on a great circle so smoothing handles the date line."""
    lat1, lon1 = _validated_coordinates(lat1, lon1)
    lat2, lon2 = _validated_coordinates(lat2, lon2)
    fraction = max(0.0, min(1.0, float(fraction)))
    if fraction <= 0.0:
        return lat1, lon1
    if fraction >= 1.0:
        return lat2, lon2

    phi1, lam1 = math.radians(lat1), math.radians(lon1)
    phi2, lam2 = math.radians(lat2), math.radians(lon2)
    delta = 2.0 * math.asin(min(1.0, math.sqrt(
        math.sin((phi2 - phi1) / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin((lam2 - lam1) / 2.0) ** 2
    )))
    if delta <= 1e-12:
        return lat2, lon2
    sin_delta = math.sin(delta)
    if abs(sin_delta) <= 1e-12:
        return lat2, lon2
    first = math.sin((1.0 - fraction) * delta) / sin_delta
    second = math.sin(fraction * delta) / sin_delta
    x = first * math.cos(phi1) * math.cos(lam1) + second * math.cos(phi2) * math.cos(lam2)
    y = first * math.cos(phi1) * math.sin(lam1) + second * math.cos(phi2) * math.sin(lam2)
    z = first * math.sin(phi1) + second * math.sin(phi2)
    return math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x))


def _angle_delta(current, target):
    """Shortest signed turn from the current course to the target course."""
    return ((float(target) - float(current) + 540.0) % 360.0) - 180.0


def resolve_simconnect_dll():
    """Resolve an explicit DLL override, then the copy bundled with the app."""
    override = os.environ.get("MSFS_SIMCONNECT_DLL", "").strip().strip('"')
    candidates = []
    if override:
        candidates.append(os.path.abspath(os.path.expandvars(os.path.expanduser(override))))
    if not override or os.path.abspath(override) != os.path.abspath(BUNDLED_SIMCONNECT_DLL):
        candidates.append(BUNDLED_SIMCONNECT_DLL)

    for path in candidates:
        if not os.path.isfile(path):
            if path == candidates[0]:
                print(f"[SimConnect] DLL not found: {path}")
            continue
        try:
            lib = ctypes.WinDLL(path)
            if not hasattr(lib, "SimConnect_Open"):
                print(f"[SimConnect] Not a compatible SimConnect DLL: {path}")
                continue
        except (OSError, AttributeError) as e:
            print(f"[SimConnect] Cannot load {path}: {e}")
            continue
        return path

    print("[SimConnect] No usable SimConnect.dll found")
    return None


def configure_simconnect_library():
    dll_path = resolve_simconnect_dll()
    if dll_path:
        import SimConnect.SimConnect as sc_module
        sc_module._library_path = dll_path
        print(f"[SimConnect] Using SimConnect DLL: {dll_path}")
        return dll_path
    print("[SimConnect] Place a compatible SimConnect.dll beside the program or set MSFS_SIMCONNECT_DLL.")
    return None


def _ensure_ex1_api(sm):
    """Bind the newer EX1 spawn API when the loaded DLL provides it."""
    dll = sm.dll
    if getattr(dll, "_ex1_bound", False):
        return getattr(dll, "AICreateNonATCAircraft_EX1", None) is not None

    raw = dll.SimConnect
    fn = getattr(raw, "SimConnect_AICreateNonATCAircraft_EX1", None)
    if fn is None:
        dll._ex1_bound = True
        return False

    fn.restype = HRESULT
    # The SDK declares InitPos by value; passing byref corrupts the native call.
    fn.argtypes = [
        HANDLE, c_char_p, c_char_p, c_char_p,
        SIMCONNECT_DATA_INITPOSITION, DWORD,
    ]

    def _ex1_create(h, title, livery, tail, init_pos, request_id):
        return fn(h, title, livery, tail, init_pos, request_id)

    dll.AICreateNonATCAircraft_EX1 = _ex1_create
    dll._ex1_bound = True
    print("[SimConnect] EX1 AI spawn API ready")
    return True


def _ensure_legacy_spawn_api(sm):
    """Bind the original spawn call for SimConnect runtimes without EX1."""
    dll = sm.dll
    if getattr(dll, "_legacy_spawn_bound", False):
        return getattr(dll, "AICreateNonATCAircraft", None) is not None

    raw = dll.SimConnect
    fn = getattr(raw, "SimConnect_AICreateNonATCAircraft", None)
    if fn is None:
        dll._legacy_spawn_bound = True
        return False

    fn.restype = HRESULT
    # The legacy SDK signature also passes InitPos by value.
    fn.argtypes = [
        HANDLE, c_char_p, c_char_p, SIMCONNECT_DATA_INITPOSITION, DWORD,
    ]

    def _legacy_create(h, title, tail, init_pos, request_id):
        return fn(h, title, tail, init_pos, request_id)

    dll.AICreateNonATCAircraft = _legacy_create
    dll._legacy_spawn_bound = True
    print("[SimConnect] Legacy AI spawn API ready")
    return True


def _ensure_parked_ex1_api(sm):
    """Bind EX1 parked spawning; modular models additionally accept a livery name."""
    dll = sm.dll
    if getattr(dll, "_parked_ex1_bound", False):
        return getattr(dll, "AICreateParkedATCAircraft_EX1", None) is not None

    fn = getattr(dll.SimConnect, "SimConnect_AICreateParkedATCAircraft_EX1", None)
    if fn is None:
        dll._parked_ex1_bound = True
        return False

    fn.restype = HRESULT
    fn.argtypes = [HANDLE, c_char_p, c_char_p, c_char_p, c_char_p, DWORD]

    def _parked_ex1_create(h, title, livery, tail, airport, request_id):
        return fn(h, title, livery, tail, airport, request_id)

    dll.AICreateParkedATCAircraft_EX1 = _parked_ex1_create
    dll._parked_ex1_bound = True
    print("[SimConnect] EX1 parked-aircraft API ready")
    return True


class AISpawnManager:
    """Sequential AI spawns with ASSIGNED_OBJECT_ID tracking and position updates."""

    REQUEST_ID_BASE = 10000
    SPAWN_TIMEOUT_SEC = 20.0

    def __init__(self, sm):
        self.sm = sm
        self._has_ex1_api = _ensure_ex1_api(sm)
        self._has_legacy_api = _ensure_legacy_spawn_api(sm)
        self._has_parked_ex1_api = _ensure_parked_ex1_api(sm)
        if self._has_ex1_api:
            print("[SimConnect] Using EX1 aircraft spawning")
        elif self._has_legacy_api:
            print("[SimConnect] EX1 unavailable; using legacy aircraft spawning")
        else:
            print("[SimConnect] AI spawn API unavailable; player-position tracking remains enabled")
        self.pending_by_request = {}
        self.pending_by_send_id = {}
        # Timed-out requests can still receive late assignments or exceptions.
        # Keep bounded tombstones so late events cannot corrupt the next spawn.
        self._retired_request_ids = set()
        self._retired_object_ids = {}
        self._retired_send_ids = {}
        self._dispatch_callback_count = 0
        self._dispatch_assignment_count = 0
        self._dispatch_exception_count = 0
        self._prefer_legacy_api = False
        self.spawn_queue = []
        self.spawning = False
        self.current_req_id = None
        self.spawn_started_at = 0.0
        self._next_request_id = self.REQUEST_ID_BASE
        self.pos_def_id = None
        self.transponder_state_def_id = None
        self.ground_altitude_def_id = None
        self._ground_altitude_requests = {}
        self._ground_altitude_lock = threading.Lock()
        self.player_lat = 0.0
        self.player_lon = 0.0
        self.player_alt = 3000.0
        self.player_airport_icao = PLAYER_AIRPORT_ICAO
        self._has_parked_legacy_api = hasattr(
            self.sm.dll.SimConnect, "SimConnect_AICreateParkedATCAircraft"
        )
        self._has_parked_api = (
            self._has_parked_ex1_api or self._has_parked_legacy_api
        )
        self._patch_dispatch()

    def set_player_position(self, lat, lon, alt):
        if lat is not None and lon is not None:
            self.player_lat = float(lat)
            self.player_lon = float(lon)
        if alt is not None:
            self.player_alt = float(alt)

    def _alloc_request_id(self):
        rid = self._next_request_id
        self._next_request_id += 1
        return rid

    def _remember_retired_request(self, request_id):
        if request_id is None:
            return
        self._retired_request_ids.add(int(request_id))
        while len(self._retired_request_ids) > 512:
            oldest_request_id = min(self._retired_request_ids)
            self._retired_request_ids.remove(oldest_request_id)
            self._retired_object_ids.pop(oldest_request_id, None)

    def _remember_retired_send_id(self, send_id, request_id):
        if send_id is None or request_id is None:
            return
        self._retired_send_ids[int(send_id)] = int(request_id)
        while len(self._retired_send_ids) > 512:
            self._retired_send_ids.pop(min(self._retired_send_ids), None)

    def _forget_request(self, request_id, remember_late=False):
        if request_id is None:
            return None
        request_id = int(request_id)
        job = self.pending_by_request.pop(request_id, None)
        for send_id, mapped_request_id in list(self.pending_by_send_id.items()):
            if mapped_request_id == request_id:
                self.pending_by_send_id.pop(send_id, None)
                if remember_late:
                    self._remember_retired_send_id(send_id, request_id)
        if remember_late:
            self._remember_retired_request(request_id)
        return job

    def _retry_legacy_spawn(self, job, reason, request_id=None):
        """Retry an EX1 airborne spawn once through the legacy SimConnect API."""
        if (job is None or not self._has_legacy_api
                or job.get("_spawn_api") != "ex1"
                or job.get("_legacy_retry_attempted")
                or job.get("_cancel_after_assignment")):
            return False

        request_id = self.current_req_id if request_id is None else request_id
        self._forget_request(request_id, remember_late=True)
        job["_legacy_retry_attempted"] = True
        job["_force_legacy_api"] = True
        self._prefer_legacy_api = True
        self.spawning = False
        self.current_req_id = None
        self.spawn_started_at = 0.0
        log_action("simconnect.ai_spawn_legacy_fallback",
                   request_id=request_id, callsign=job["tail"],
                   title=job["title"], reason=str(reason),
                   subsequent_requests_use_legacy=True)
        print(f"[Spawn] EX1 produced no object for {job['tail']}; retrying once with legacy API")
        self._try_spawn_next()
        return True

    def _patch_dispatch(self):
        original = self.sm.my_dispatch_proc
        recv_assigned = int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_ASSIGNED_OBJECT_ID)
        recv_exception = int(SIMCONNECT_RECV_ID.SIMCONNECT_RECV_ID_EXCEPTION)
        recv_simobject_data = getattr(
            SIMCONNECT_RECV_ID, "SIMCONNECT_RECV_ID_SIMOBJECT_DATA", None
        )
        if recv_simobject_data is not None:
            recv_simobject_data = int(recv_simobject_data)

        def patched(p_data, cb_data, p_context):
            try:
                self._dispatch_callback_count += 1
                dw_id = int(p_data.contents.dwID)
                if dw_id == recv_assigned:
                    evt = cast(p_data, POINTER(SIMCONNECT_RECV_ASSIGNED_OBJECT_ID)).contents
                    request_id = int(evt.dwRequestID)
                    object_id = int(evt.dwObjectID)
                    self._dispatch_assignment_count += 1
                    log_action("simconnect.dispatch_assignment_received",
                               request_id=request_id, object_id=object_id)
                    self._on_object_id(request_id, object_id)
                elif (recv_simobject_data is not None
                      and dw_id == recv_simobject_data):
                    data = cast(
                        p_data, POINTER(SIMCONNECT_RECV_SIMOBJECT_DATA)
                    ).contents
                    self._on_simobject_data(data)
                elif dw_id == recv_exception:
                    exc = cast(p_data, POINTER(SIMCONNECT_RECV_EXCEPTION)).contents
                    self._dispatch_exception_count += 1
                    log_action("simconnect.dispatch_exception_received",
                               exception_code=int(exc.dwException),
                               send_id=int(exc.dwSendID),
                               unknown_send_id=int(exc.UNKNOWN_SENDID))
                    self._on_exception(exc)
            except Exception as exc:
                log_action("simconnect.dispatch_hook_error", error=str(exc))
                print(f"[SimConnect] Dispatch hook failed: {exc}")
            return original(p_data, cb_data, p_context)

        self.sm.my_dispatch_proc = patched
        # SimConnect captures a ctypes callback when it is initialized. Rebuild
        # that callback after replacing the Python dispatcher, otherwise AI
        # object-assignment events never reach AISpawnManager.
        dispatch_factory = getattr(self.sm.dll, "DispatchProc", None)
        callback_rebuilt = False
        if dispatch_factory is not None:
            try:
                self.sm.my_dispatch_proc_rd = dispatch_factory(patched)
                callback_rebuilt = True
            except Exception as exc:
                log_action("simconnect.dispatch_callback_rebind_failed", error=str(exc))
                print(f"[SimConnect] Could not re-register dispatch callback: {exc}")
        log_action("simconnect.dispatch_hook_installed",
                   callback_rebuilt=callback_rebuilt,
                   ex1_api=self._has_ex1_api,
                   legacy_api=self._has_legacy_api)

    def _ensure_ground_altitude_definition(self):
        """Define a one-shot SimConnect read for surface height and object position."""
        if self.ground_altitude_def_id is not None:
            return True
        if not SIMCONNECT_AVAILABLE:
            return False
        try:
            definition = self.sm.new_def_id()
            fields = (
                (b"GROUND ALTITUDE", b"Meters"),
                (b"PLANE LATITUDE", b"Degrees"),
                (b"PLANE LONGITUDE", b"Degrees"),
            )
            for datum_name, units_name in fields:
                hr = self.sm.dll.AddToDataDefinition(
                    self.sm.hSimConnect, definition.value, datum_name, units_name,
                    SIMCONNECT_DATATYPE.SIMCONNECT_DATATYPE_FLOAT64,
                    0, SIMCONNECT_UNUSED,
                )
                if not self.sm.IsHR(hr, 0):
                    log_action("simconnect.ground_altitude_definition_failed",
                               datum=datum_name.decode("ascii"), hresult=str(hr))
                    return False
            self.ground_altitude_def_id = definition
            return True
        except Exception as exc:
            log_action("simconnect.ground_altitude_definition_failed",
                       error=str(exc))
            return False

    def _complete_ground_altitude_request(
            self, request_id, object_id, define_id, altitude_ft=None,
            latitude=None, longitude=None, error=""):
        """Validate a one-shot SimObject reply and wake its waiting caller."""
        request_id = int(request_id)
        with self._ground_altitude_lock:
            pending = self._ground_altitude_requests.get(request_id)
            if pending is None:
                return False
            if not error and int(object_id) != pending["object_id"]:
                error = "object_id_mismatch"
            if (not error and self.ground_altitude_def_id is not None
                    and int(define_id) != int(self.ground_altitude_def_id.value)):
                error = "definition_id_mismatch"
            if not error:
                altitude_ft = _finite_float(altitude_ft)
                try:
                    latitude, longitude = _validated_coordinates(latitude, longitude)
                except (TypeError, ValueError, OverflowError):
                    error = "invalid_object_coordinates"
                if (not error and (altitude_ft is None
                                   or not ARRIVAL_GROUND_ALTITUDE_MIN_FT
                                   <= altitude_ft
                                   <= ARRIVAL_GROUND_ALTITUDE_MAX_FT)):
                    error = "ground_altitude_out_of_range"
                if (not error and _haversine_km(
                        pending["latitude"], pending["longitude"],
                        latitude, longitude,
                ) > ARRIVAL_GROUND_POSITION_TOLERANCE_KM):
                    error = "object_position_mismatch"
            pending["error"] = str(error or "")
            if not error:
                pending["altitude_ft"] = altitude_ft
                pending["object_latitude"] = latitude
                pending["object_longitude"] = longitude
            pending["event"].set()
        return not bool(error)

    def _on_simobject_data(self, data):
        """Receive a SimConnect_RequestDataOnSimObject response for an AI object."""
        try:
            request_id = int(data.dwRequestID)
            object_id = int(data.dwObjectID)
            define_id = int(data.dwDefineID)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        with self._ground_altitude_lock:
            pending = self._ground_altitude_requests.get(request_id)
        if pending is None:
            return False
        if int(getattr(data, "dwDefineCount", 0)) < 3:
            return self._complete_ground_altitude_request(
                request_id, object_id, define_id,
                error="simconnect_response_missing_data",
            )
        try:
            values = cast(data.dwData, POINTER(ctypes.c_double * 3)).contents
            altitude_m, latitude, longitude = (float(values[index])
                                               for index in range(3))
            altitude_ft = altitude_m * 3.28084
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            return self._complete_ground_altitude_request(
                request_id, object_id, define_id,
                error=f"simconnect_response_parse_error:{exc}",
            )
        return self._complete_ground_altitude_request(
            request_id, object_id, define_id, altitude_ft,
            latitude, longitude,
        )

    def query_ground_altitude_ft(self, object_id, latitude, longitude,
                                 timeout=ARRIVAL_GROUND_QUERY_TIMEOUT_SEC):
        """Read the MSFS terrain height below an AI SimObject, in feet MSL."""
        if object_id is None or not self._ensure_ground_altitude_definition():
            return None
        try:
            latitude, longitude = _validated_coordinates(latitude, longitude)
            request = self.sm.new_request_id()
            request_id = int(getattr(request, "value", request))
            event = threading.Event()
            pending = {
                "object_id": int(object_id),
                "latitude": latitude,
                "longitude": longitude,
                "event": event,
                "altitude_ft": None,
                "error": "",
            }
            with self._ground_altitude_lock:
                self._ground_altitude_requests[request_id] = pending
            hr = self.sm.dll.RequestDataOnSimObject(
                self.sm.hSimConnect,
                request,
                self.ground_altitude_def_id.value,
                DWORD(int(object_id)),
                SIMCONNECT_PERIOD.SIMCONNECT_PERIOD_ONCE,
                SIMCONNECT_DATA_REQUEST_FLAG.SIMCONNECT_DATA_REQUEST_FLAG_DEFAULT,
                DWORD(0), DWORD(0), DWORD(0),
            )
            if not self.sm.IsHR(hr, 0):
                with self._ground_altitude_lock:
                    self._ground_altitude_requests.pop(request_id, None)
                log_action("simconnect.ground_altitude_request_failed",
                           object_id=int(object_id), request_id=request_id,
                           hresult=str(hr))
                return None
            timeout = _finite_float(timeout, ARRIVAL_GROUND_QUERY_TIMEOUT_SEC)
            timeout = max(0.05, min(5.0, timeout))
            if not event.wait(timeout):
                with self._ground_altitude_lock:
                    self._ground_altitude_requests.pop(request_id, None)
                log_action("simconnect.ground_altitude_request_timeout",
                           object_id=int(object_id), request_id=request_id,
                           timeout_sec=timeout)
                return None
            with self._ground_altitude_lock:
                self._ground_altitude_requests.pop(request_id, None)
            if pending["error"]:
                log_action("simconnect.ground_altitude_response_rejected",
                           object_id=int(object_id), request_id=request_id,
                           reason=pending["error"])
                return None
            log_action("simconnect.ground_altitude_received",
                       object_id=int(object_id), request_id=request_id,
                       altitude_ft=round(pending["altitude_ft"], 2),
                       latitude=round(pending["object_latitude"], 6),
                       longitude=round(pending["object_longitude"], 6))
            return pending["altitude_ft"]
        except Exception as exc:
            if "request_id" in locals():
                with self._ground_altitude_lock:
                    self._ground_altitude_requests.pop(request_id, None)
            log_action("simconnect.ground_altitude_request_error",
                       object_id=int(object_id), error=str(exc))
            return None

    def _on_object_id(self, request_id, object_id):
        request_id = int(request_id)
        object_id = int(object_id)
        job = self.pending_by_request.get(request_id)
        if job is None:
            was_retired = request_id in self._retired_request_ids
            self._forget_request(request_id)
            if was_retired:
                known_object_id = self._retired_object_ids.get(request_id)
                if known_object_id == object_id:
                    log_action("simconnect.ai_spawn_duplicate_assignment",
                               request_id=request_id, object_id=object_id)
                    return
                if known_object_id is not None:
                    log_action("simconnect.ai_spawn_duplicate_object_assignment",
                               request_id=request_id, object_id=object_id,
                               known_object_id=known_object_id)
                else:
                    log_action("simconnect.ai_spawn_late_assignment",
                               request_id=request_id, object_id=object_id)
                print(f"[Spawn] Removing late orphan object {object_id} for request {request_id}")
                self.remove_aircraft(object_id)
            else:
                log_action("simconnect.ai_spawn_unmatched_assignment",
                           request_id=request_id, object_id=object_id)
            return
        self._forget_request(request_id, remember_late=True)
        if job["dummy"].ai_id is not None:
            if job["dummy"].ai_id != object_id:
                self.remove_aircraft(object_id)
            self._remember_retired_request(request_id)
            self._retired_object_ids[request_id] = job["dummy"].ai_id
            return
        self._remember_retired_request(request_id)
        self._retired_object_ids[request_id] = object_id
        job["dummy"].ai_id = object_id
        job["dummy"].spawn_confirmed = True
        if job.get("_cancel_after_assignment"):
            log_action("simconnect.ai_spawn_cancelled_after_assignment",
                       request_id=request_id, object_id=object_id,
                       callsign=job["tail"], reason=job.get("_cancel_reason"))
            self.remove_aircraft(object_id)
            self._notify_spawn_result(job, False, "spawn cancelled after arrival touchdown")
            self._finish_current_spawn(job)
            return
        mode = job.get("spawn_mode", "airborne")
        report_altitude = job.get("report_altitude", mode == "airborne")
        if report_altitude:
            dummy = job["dummy"]
            enable_altitude_reporting = getattr(
                dummy, "_enable_altitude_reporting", None
            )
            if callable(enable_altitude_reporting):
                enable_altitude_reporting(force=True)
            else:
                active = self.set_aircraft_transponder_altitude(
                    object_id, job.get("tail")
                )
                if hasattr(dummy, "transponder_mode_active"):
                    dummy.transponder_mode_active = bool(active)
        log_action("simconnect.ai_spawn_confirmed", request_id=request_id,
                   object_id=int(object_id), callsign=job["tail"], mode=mode,
                   position=job.get("_position_diagnostics"))
        print(f"[Spawn] {job['tail']} assigned object id {object_id} ({mode})")
        self._notify_spawn_result(job, True, "")
        self._finish_current_spawn(job)

    def _on_exception(self, exc):
        exc_code = int(exc.dwException)
        unknown_send_id = int(exc.UNKNOWN_SENDID)
        send_id = int(exc.dwSendID)
        req_id = self.pending_by_send_id.get(unknown_send_id)
        if req_id is None:
            req_id = self.pending_by_send_id.get(send_id)
        if req_id is None:
            retired_req_id = self._retired_send_ids.pop(unknown_send_id, None)
            if retired_req_id is None:
                retired_req_id = self._retired_send_ids.pop(send_id, None)
            if retired_req_id is not None:
                log_action("simconnect.ai_spawn_late_exception",
                           request_id=retired_req_id, exception_code=exc_code,
                           unknown_send_id=unknown_send_id, send_id=send_id)
                return
        job = self.pending_by_request.get(req_id) if req_id is not None else None
        if job is None:
            log_action("simconnect.unmatched_exception", request_id=req_id,
                       current_request_id=self.current_req_id,
                       unknown_send_id=unknown_send_id, send_id=send_id,
                       exception_code=exc_code)
            return

        try:
            name = SIMCONNECT_EXCEPTION(exc_code).name
        except ValueError:
            name = f"exception_{exc_code}"

        log_action("simconnect.ai_spawn_exception", request_id=req_id,
                   callsign=job["tail"], title=job["title"],
                   exception=name, exception_code=exc_code)
        if exc_code == CREATE_OBJECT_FAILED:
            print(f"[Spawn] {job['tail']}: {name} (title={job['title']!r})")
        if self._retry_legacy_spawn(job, name, req_id):
            return
        self._forget_request(req_id, remember_late=True)
        self._fail_current_spawn(name, job)

    @staticmethod
    def _notify_spawn_result(job, success, reason=""):
        callback = job.get("on_result")
        if callback is None:
            return
        job["on_result"] = None
        try:
            callback(bool(success), str(reason or ""))
        except Exception as exc:
            print(f"[Spawn] Result callback failed: {exc}")

    def cancel_queued_spawn(self, dummy, reason="cancelled"):
        """Cancel an unstarted spawn, or remove its object if assignment is late."""
        for job in list(self.spawn_queue):
            if job.get("dummy") is not dummy:
                continue
            if self.spawning and self.spawn_queue and self.spawn_queue[0] is job:
                if job.get("_cancel_after_assignment"):
                    return "in_flight"
                job["_cancel_after_assignment"] = True
                job["_cancel_reason"] = str(reason or "cancelled")
                log_action("simconnect.ai_spawn_cancel_requested",
                           request_id=self.current_req_id, callsign=job.get("tail"),
                           in_flight=True, reason=job["_cancel_reason"])
                return "in_flight"

            self.spawn_queue.remove(job)
            self._notify_spawn_result(job, False, reason)
            log_action("simconnect.ai_spawn_cancelled_before_start",
                       callsign=job.get("tail"), reason=str(reason or "cancelled"))
            if not self.spawning:
                self._try_spawn_next()
            return "removed"
        return "not_pending"

    def _finish_current_spawn(self, job):
        if self.spawn_queue and self.spawn_queue[0] is job:
            self.spawn_queue.pop(0)
        self.spawning = False
        self.current_req_id = None
        if SPAWN_SETTLE_SEC > 0:
            time.sleep(SPAWN_SETTLE_SEC)
        self._try_spawn_next()

    def _fail_current_spawn(self, reason, job=None):
        if job is None and self.spawn_queue:
            job = self.spawn_queue[0]
        if self.current_req_id is not None:
            self._forget_request(self.current_req_id, remember_late=True)
        self.spawning = False
        self.current_req_id = None

        if job is not None:
            if job["dummy"].ai_id is not None:
                self._notify_spawn_result(job, True, "")
                self._finish_current_spawn(job)
                return
            self._notify_spawn_result(job, False, reason)
            print(f"[Spawn] Failed for {job['tail']}: {reason}")
            if self.spawn_queue and self.spawn_queue[0] is job:
                self.spawn_queue.pop(0)

        self._try_spawn_next()

    def tick(self):
        """Unblock the spawn queue if the sim never returns an object id."""
        if not self.spawning or self.spawn_started_at <= 0:
            return

        job = self.spawn_queue[0] if self.spawn_queue else None
        if job and job["dummy"].ai_id is not None:
            self._finish_current_spawn(job)
            return

        if (time.time() - self.spawn_started_at) > self.SPAWN_TIMEOUT_SEC:
            baseline = (job or {}).get("_dispatch_baseline", (0, 0, 0))
            log_action(
                "simconnect.ai_spawn_timeout",
                request_id=self.current_req_id,
                callsign=(job or {}).get("tail"),
                title=(job or {}).get("title"),
                api=(job or {}).get("_spawn_api"),
                elapsed_sec=time.time() - self.spawn_started_at,
                dispatch_callbacks=max(0, self._dispatch_callback_count - baseline[0]),
                assignment_events=max(0, self._dispatch_assignment_count - baseline[1]),
                exception_events=max(0, self._dispatch_exception_count - baseline[2]),
            )
            if self._retry_legacy_spawn(
                    job, "timeout waiting for object id", self.current_req_id):
                return
            self._fail_current_spawn("timeout waiting for object id")

    def queue_spawn(self, dummy, title, tail, lat, lon, alt, heading,
                    ground_speed=0, spawn_mode="airborne", airport_icao="",
                    on_result=None, source_dst_nm=None, use_parked_api=None,
                    allow_coordinate_fallback=True, report_altitude=None):
        if use_parked_api is None:
            use_parked_api = spawn_mode == "parked"
        if report_altitude is None:
            report_altitude = spawn_mode == "airborne"

        self.spawn_queue.append({
            "dummy": dummy,
            "title": title,
            "tail": _sanitize_tail(tail),
            "lat": lat,
            "lon": lon,
            "alt": _numeric_alt(alt),
            "heading": float(heading or 0),
            "ground_speed": float(ground_speed or 0),
            "spawn_mode": spawn_mode,
            "airport_icao": (airport_icao or "").upper()[:8],
            "use_parked_api": bool(use_parked_api),
            "allow_coordinate_fallback": bool(allow_coordinate_fallback),
            "report_altitude": bool(report_altitude),
            "source_dst_nm": source_dst_nm,
            "on_result": on_result,
        })
        self._try_spawn_next()

    def _apply_gate_sync_spawn_policy(self, job):
        """Keep airport-managed parked spawns away from GateSync reservations."""
        if job.get("spawn_mode") != "parked":
            return True

        reader = job.get("gate_sync_reader") or getattr(self, "gate_sync_reader", None)
        if reader is None:
            return True

        airport = job.get("airport_icao")
        if not reader.has_active_gates(airport):
            return True

        gate = reader.nearby_gate(
            job.get("lat"), job.get("lon"), airport_icao=airport,
            radius_m=DEFAULT_GATE_MATCH_RADIUS_M,
        )
        if gate is not None:
            job["_gate_sync_block_reason"] = "spawn position matches a reserved gate"
            log_action("msfs.ai_spawn_blocked_by_gate_sync",
                       callsign=job.get("tail"), airport=airport,
                       gate=gate.get("id"), gate_status=gate.get("status"))
            return False

        if not job.get("use_parked_api"):
            return True
        if not job.get("allow_coordinate_fallback", True):
            job["_gate_sync_block_reason"] = "parked filler blocked by GateSync reservations"
            return False

        job["use_parked_api"] = False
        log_action("msfs.ai_spawn_uses_adsb_gate_position",
                   callsign=job.get("tail"), airport=airport,
                   reason="airport parking API cannot exclude reserved gates")
        return True

    def _build_init_position(self, job):
        lat, lon = _clamp_near_player(job["lat"], job["lon"], self.player_lat, self.player_lon)
        alt = job["alt"]
        coordinate_parked_spawn = (
            job.get("spawn_mode") == "parked"
            and not job.get("use_parked_api", True)
        )
        gs = 0.0 if coordinate_parked_spawn else float(job.get("ground_speed") or 0)
        if coordinate_parked_spawn:
            alt = max(0.0, alt)
            on_ground = 1
        else:
            if alt < 500 and gs > 40:
                alt = max(500.0, self.player_alt)
            elif alt < 50 and gs <= 40:
                alt = max(alt, 0.0)
            on_ground = 1 if gs < 30 and alt < 1000 else 0

        if on_ground:
            airspeed = 0
        else:
            cruise_speed = _finite_float(
                getattr(INITPOSITION_AIRSPEED_CRUISE, "value", None), 320.0
            ) or 320.0
            initial_speed = gs if gs > 40.0 else cruise_speed
            airspeed = int(max(60.0, min(AI_MAX_AIRSPEED_KT, initial_speed)))

        return SIMCONNECT_DATA_INITPOSITION(
            Latitude=lat, Longitude=lon, Altitude=alt,
            Pitch=0.0, Bank=0.0, Heading=job["heading"] % 360.0,
            OnGround=on_ground, Airspeed=airspeed,
        )

    def _try_spawn_next(self):
        if self.spawning or not self.spawn_queue:
            return

        job = self.spawn_queue[0]
        if not self._apply_gate_sync_spawn_policy(job):
            reason = job.get("_gate_sync_block_reason") or "GateSync reservation"
            self._fail_current_spawn(reason, job)
            return

        try:
            init_pos = self._build_init_position(job)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            log_action(
                "simconnect.ai_spawn_invalid_position",
                callsign=job.get("tail"),
                spawn_mode=job.get("spawn_mode", "airborne"),
                requested_position={
                    "latitude": job.get("lat"),
                    "longitude": job.get("lon"),
                    "altitude_ft": job.get("alt"),
                    "heading_deg": job.get("heading"),
                },
                player_position={
                    "latitude": self.player_lat,
                    "longitude": self.player_lon,
                    "altitude_ft": self.player_alt,
                },
                source_dst_nm=job.get("source_dst_nm"),
                error=str(exc),
            )
            self._fail_current_spawn(f"invalid spawn position: {exc}", job)
            return

        requested_lat, requested_lon = _validated_coordinates(job["lat"], job["lon"])
        player_lat, player_lon = _validated_coordinates(self.player_lat, self.player_lon)
        final_lat, final_lon = _validated_coordinates(
            init_pos.Latitude, init_pos.Longitude
        )
        requested_distance_km = _haversine_km(
            player_lat, player_lon, requested_lat, requested_lon
        )
        final_distance_km = _haversine_km(
            player_lat, player_lon, final_lat, final_lon
        )
        source_dst_nm = _finite_simvar(job.get("source_dst_nm"))
        job["_position_diagnostics"] = {
            "requested": {"lat": round(requested_lat, 6),
                          "lon": round(requested_lon, 6)},
            "player": {"lat": round(player_lat, 6),
                       "lon": round(player_lon, 6)},
            "final": {"lat": round(final_lat, 6),
                      "lon": round(final_lon, 6)},
            "requested_distance_km": round(requested_distance_km, 2),
            "final_distance_km": round(final_distance_km, 2),
            "position_clamped": not math.isclose(
                requested_lat, final_lat, abs_tol=1e-7
            ) or not math.isclose(requested_lon, final_lon, abs_tol=1e-7),
            "source_dst_nm": source_dst_nm,
            "source_dst_km": round(source_dst_nm * 1.852, 2)
            if source_dst_nm is not None else None,
            "requested_alt_ft": round(float(job["alt"]), 1),
            "spawn_alt_ft": round(float(init_pos.Altitude), 1),
            "coordinate_position_used": (
                job.get("spawn_mode") != "parked"
                or not job.get("use_parked_api", True)
            ),
        }
        self.spawning = True

        req_id = self._alloc_request_id()
        self.current_req_id = req_id
        self.spawn_started_at = time.time()
        job["_dispatch_baseline"] = (
            self._dispatch_callback_count,
            self._dispatch_assignment_count,
            self._dispatch_exception_count,
        )
        self.pending_by_request[req_id] = job
        mode = job.get("spawn_mode", "airborne")
        log_action("simconnect.ai_spawn_requested", request_id=req_id,
                   callsign=job["tail"], title=job["title"], mode=mode,
                   airport=job.get("airport_icao") or None,
                   position=job["_position_diagnostics"])

        job["_spawn_api"] = "unknown"
        try:
            # The current title catalog is based on legacy aircraft.cfg/VMR
            # entries. Passing an empty EX1 livery selects the default; resolving
            # a particular modular livery via enumeration is not implemented yet.
            if (mode == "parked" and job.get("use_parked_api", True)
                    and job.get("airport_icao") and self._has_parked_ex1_api):
                job["_spawn_api"] = "parked_ex1"
                hr = self.sm.dll.AICreateParkedATCAircraft_EX1(
                    self.sm.hSimConnect,
                    job["title"].encode("utf-8"),
                    b"",
                    job["tail"].encode("utf-8"),
                    job["airport_icao"].encode("utf-8"),
                    req_id,
                )
                mode_label = f"parked EX1@{job['airport_icao']}"
            elif (mode == "parked" and job.get("use_parked_api", True)
                  and job.get("airport_icao") and self._has_parked_legacy_api):
                job["_spawn_api"] = "parked_legacy"
                hr = self.sm.dll.AICreateParkedATCAircraft(
                    self.sm.hSimConnect,
                    job["title"].encode("utf-8"),
                    job["tail"].encode("utf-8"),
                    job["airport_icao"].encode("utf-8"),
                    req_id,
                )
                mode_label = f"parked@{job['airport_icao']}"
            elif (self._has_ex1_api and not self._prefer_legacy_api
                  and not job.get("_force_legacy_api")):
                job["_spawn_api"] = "ex1"
                hr = self.sm.dll.AICreateNonATCAircraft_EX1(
                    self.sm.hSimConnect,
                    job["title"].encode("utf-8"),
                    b"",
                    job["tail"].encode("utf-8"),
                    init_pos,
                    req_id,
                )
                mode_label = ("parked coordinate EX1" if mode == "parked"
                              else "airborne EX1")
            elif self._has_legacy_api:
                job["_spawn_api"] = "legacy"
                hr = self.sm.dll.AICreateNonATCAircraft(
                    self.sm.hSimConnect,
                    job["title"].encode("utf-8"),
                    job["tail"].encode("utf-8"),
                    init_pos,
                    req_id,
                )
                mode_label = ("parked coordinate legacy" if mode == "parked"
                              else "airborne legacy")
            else:
                raise RuntimeError("No supported SimConnect AI spawn API is available")

            send_id = DWORD(0)
            self.sm.dll.GetLastSentPacketID(self.sm.hSimConnect, byref(send_id))
            send_id_value = int(send_id.value)
            if self.pending_by_request.get(req_id) is job:
                self.pending_by_send_id[send_id_value] = req_id
            else:
                # A very fast dispatch callback may have completed or retired
                # this request before GetLastSentPacketID returned.
                self._remember_retired_send_id(send_id_value, req_id)

            if self.sm.IsHR(hr, 0):
                log_action("simconnect.ai_spawn_request_accepted", request_id=req_id,
                           callsign=job["tail"], mode=mode_label)
                print(f"[Spawn] {mode_label} request sent for {job['tail']} "
                      f"(title={job['title']!r}) req={req_id}")
            else:
                log_action("simconnect.ai_spawn_request_rejected", request_id=req_id,
                           callsign=job["tail"], mode=mode_label, hresult=str(hr))
                if not self._retry_legacy_spawn(job, f"HRESULT={hr}", req_id):
                    self._forget_request(req_id, remember_late=True)
                    self._fail_current_spawn(f"HRESULT={hr}", job)
        except Exception as e:
            log_action("simconnect.ai_spawn_request_error", request_id=req_id,
                       callsign=job["tail"], mode=mode, error=str(e))
            if not self._retry_legacy_spawn(job, str(e), req_id):
                self._forget_request(req_id, remember_late=True)
                self._fail_current_spawn(str(e), job)

    def _ensure_transponder_state_definition(self):
        """Register the writable transponder-mode SimVar for AI SimObjects."""
        if getattr(self, "transponder_state_def_id", None) is not None:
            return True
        if not SIMCONNECT_AVAILABLE:
            return False
        try:
            definition = self.sm.new_def_id()
            hr = self.sm.dll.AddToDataDefinition(
                self.sm.hSimConnect, definition.value,
                b"TRANSPONDER STATE:1", b"Enum",
                SIMCONNECT_DATATYPE.SIMCONNECT_DATATYPE_INT32,
                0, SIMCONNECT_UNUSED,
            )
            if not self.sm.IsHR(hr, 0):
                log_action("simconnect.ai_transponder_definition_failed",
                           object_id=None, hresult=str(hr))
                return False
            self.transponder_state_def_id = definition
            return True
        except Exception as exc:
            log_action("simconnect.ai_transponder_definition_failed",
                       object_id=None, error=str(exc))
            return False

    def set_aircraft_transponder_altitude(self, object_id, callsign=None):
        """Enable altitude-reporting Mode C on an injected airborne AI aircraft."""
        if object_id is None or not self._ensure_transponder_state_definition():
            return False
        state = ctypes.c_int32(AI_TRANSPONDER_STATE_ALTITUDE)
        try:
            hr = self.sm.dll.SetDataOnSimObject(
                self.sm.hSimConnect, self.transponder_state_def_id.value,
                DWORD(object_id), 0, 0, sizeof(state), pointer(state),
            )
            success = bool(self.sm.IsHR(hr, 0))
        except Exception as exc:
            log_action("simconnect.ai_transponder_state_set_failed",
                       object_id=int(object_id), callsign=callsign or None,
                       state=AI_TRANSPONDER_STATE_ALTITUDE, error=str(exc))
            return False
        log_action("simconnect.ai_transponder_state_set",
                   object_id=int(object_id), callsign=callsign or None,
                   state=AI_TRANSPONDER_STATE_ALTITUDE, success=success,
                   mode="altitude_reporting")
        return success

    def _ensure_position_definition(self):
        if self.pos_def_id is not None:
            return True
        self.pos_def_id = self.sm.new_def_id()
        err = self.sm.dll.AddToDataDefinition(
            self.sm.hSimConnect, self.pos_def_id.value,
            b"Initial Position", b"",
            SIMCONNECT_DATATYPE.SIMCONNECT_DATATYPE_INITPOSITION,
            0, SIMCONNECT_UNUSED,
        )
        return self.sm.IsHR(err, 0)

    def set_aircraft_position(self, object_id, lat, lon, alt, heading,
                              ground_speed=0, pitch=0, bank=0, on_ground=False):
        if object_id is None or not self._ensure_position_definition():
            return False

        speed = _finite_float(ground_speed, 0.0) or 0.0
        if on_ground:
            speed = max(0.0, min(AI_MAX_AIRSPEED_KT, speed))
            airspeed = int(speed)
        else:
            if speed <= 0.0:
                speed = 250.0
            airspeed = int(max(60.0, min(AI_MAX_AIRSPEED_KT, speed)))
        init_pos = SIMCONNECT_DATA_INITPOSITION(
            Latitude=lat, Longitude=lon, Altitude=_numeric_alt(alt),
            Pitch=max(-AI_MAX_PITCH_DEG, min(AI_MAX_PITCH_DEG,
                                             _finite_float(pitch, 0.0))),
            Bank=max(-AI_MAX_BANK_DEG, min(AI_MAX_BANK_DEG,
                                           _finite_float(bank, 0.0))),
            Heading=(_finite_float(heading, 0.0) or 0.0) % 360.0,
            OnGround=1 if on_ground else 0,
            Airspeed=airspeed,
        )
        hr = self.sm.dll.SetDataOnSimObject(
            self.sm.hSimConnect, self.pos_def_id.value, DWORD(object_id),
            0, 0, sizeof(init_pos), pointer(init_pos),
        )
        return self.sm.IsHR(hr, 0)

    def remove_aircraft(self, object_id):
        req_id = self._alloc_request_id()
        hr = self.sm.dll.AIRemoveObject(self.sm.hSimConnect, DWORD(object_id), req_id)
        success = self.sm.IsHR(hr, 0)
        log_action("simconnect.ai_remove", object_id=object_id,
                   request_id=req_id, success=success)
        return success


def msfs_connect():
    log_action("simconnect.connect_requested", package_available=SIMCONNECT_AVAILABLE)
    if not SIMCONNECT_AVAILABLE:
        log_action("simconnect.connect_unavailable", reason=SIMCONNECT_IMPORT_ERROR)
        print(f"[SimConnect] Python-Paket nicht verfügbar ({SIMCONNECT_IMPORT_ERROR}) → Kartenmodus")
        return None
    dll_path = configure_simconnect_library()
    if not dll_path:
        log_action("simconnect.connect_failed", reason="no_compatible_dll")
        return None
    log_action("simconnect.dll_selected", path=dll_path)
    try:
        sm = SimConnect(library_path=dll_path)
        sm._spawn_manager = AISpawnManager(sm)
        spawn_mode = (
            "EX1" if sm._spawn_manager._has_ex1_api else
            "legacy" if sm._spawn_manager._has_legacy_api else
            "disabled"
        )
        dll_name = getattr(sm.dll.SimConnect, "_name", "unknown")
        log_action("simconnect.connected", dll=dll_name, ai_spawn_mode=spawn_mode,
                   parked_api=sm._spawn_manager._has_parked_api)
        print(f"[SimConnect] Connected (AI spawn: {spawn_mode}) DLL={dll_name}")
        return sm
    except Exception as e:
        log_action("simconnect.connect_failed", error=str(e), dll=dll_path)
        print(f"[SimConnect] Connection failed: {e}")
        return None


PLAYER_SIMVAR_CACHE_MS = 500
PLAYER_SIMVAR_ATTEMPTS = 30


def _player_aircraft_requests(sm):
    """One SimConnect request registry per connection.

    AircraftRequests registers every SimVar it asks for. Recreating it each tick
    leaks data definitions and request IDs until the sim's request table is full.
    """
    aq = getattr(sm, "_ltu_aircraft_requests", None)
    if aq is None:
        aq = AircraftRequests(sm, _time=PLAYER_SIMVAR_CACHE_MS,
                              _attemps=PLAYER_SIMVAR_ATTEMPTS)
        setattr(sm, "_ltu_aircraft_requests", aq)
    return aq


def _finite_simvar(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _simvar_validation_error(value, minimum=None, maximum=None):
    """Return a concise diagnostic for one raw SimConnect SimVar value."""
    if value is None:
        return "missing"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "not_numeric"
    if not math.isfinite(number):
        return "non_finite"
    if ((minimum is not None and number < minimum)
            or (maximum is not None and number > maximum)):
        return "out_of_range"
    return None


def get_player_position(sm):
    """Read a validated, fresh player position from the persistent SimConnect reader."""
    received = {}
    try:
        aq = _player_aircraft_requests(sm)
        received["PLANE_LATITUDE"] = aq.get("PLANE_LATITUDE")
        received["PLANE_LONGITUDE"] = aq.get("PLANE_LONGITUDE")
        received["PLANE_ALTITUDE"] = aq.get("PLANE_ALTITUDE")
        received["PLANE_HEADING_DEGREES_TRUE"] = aq.get(
            "PLANE_HEADING_DEGREES_TRUE"
        )
        lat = _finite_simvar(received["PLANE_LATITUDE"])
        lon = _finite_simvar(received["PLANE_LONGITUDE"])
        alt = _finite_simvar(received["PLANE_ALTITUDE"])
        hdg = _finite_simvar(received["PLANE_HEADING_DEGREES_TRUE"])
    except Exception as exc:
        coordinate_errors = {
            "PLANE_LATITUDE": _simvar_validation_error(
                received.get("PLANE_LATITUDE"), -90.0, 90.0
            ),
            "PLANE_LONGITUDE": _simvar_validation_error(
                received.get("PLANE_LONGITUDE"), -180.0, 180.0
            ),
        }
        diagnostic = {
            "reason": "simvar_request_exception",
            "latitude_available": _finite_simvar(received.get("PLANE_LATITUDE")) is not None,
            "longitude_available": _finite_simvar(received.get("PLANE_LONGITUDE")) is not None,
            "altitude_available": _finite_simvar(received.get("PLANE_ALTITUDE")) is not None,
            "heading_available": _finite_simvar(
                received.get("PLANE_HEADING_DEGREES_TRUE")
            ) is not None,
            "coordinates_in_range": False,
            "coordinate_errors": {
                name: reason for name, reason in coordinate_errors.items() if reason
            },
            "raw_position": {
                "latitude": received.get("PLANE_LATITUDE"),
                "longitude": received.get("PLANE_LONGITUDE"),
                "altitude_ft": received.get("PLANE_ALTITUDE"),
                "heading_raw_rad": received.get("PLANE_HEADING_DEGREES_TRUE"),
            },
            "received_simvars": received,
            "error": str(exc),
        }
        try:
            sm._ltu_player_position_diagnostics = diagnostic
        except Exception:
            pass
        print(f"[SimConnect] Player position request failed: {exc}")
        return None, None, None, None

    coordinate_errors = {
        "PLANE_LATITUDE": _simvar_validation_error(
            received.get("PLANE_LATITUDE"), -90.0, 90.0
        ),
        "PLANE_LONGITUDE": _simvar_validation_error(
            received.get("PLANE_LONGITUDE"), -180.0, 180.0
        ),
    }
    coordinate_errors = {
        name: reason for name, reason in coordinate_errors.items() if reason
    }
    in_range = not coordinate_errors
    diagnostic = {
        "reason": "ok" if in_range else "missing_or_out_of_range_position",
        "latitude_available": lat is not None,
        "longitude_available": lon is not None,
        "altitude_available": alt is not None,
        "heading_available": hdg is not None,
        "coordinates_in_range": in_range,
        "coordinate_errors": coordinate_errors,
        "raw_position": {
            "latitude": received.get("PLANE_LATITUDE"),
            "longitude": received.get("PLANE_LONGITUDE"),
            "altitude_ft": received.get("PLANE_ALTITUDE"),
            "heading_raw_rad": received.get("PLANE_HEADING_DEGREES_TRUE"),
        },
        "normalized_position": ({"latitude": lat, "longitude": lon}
                                if in_range else None),
        "received_simvars": received,
    }
    try:
        sm._ltu_player_position_diagnostics = diagnostic
    except Exception:
        pass
    if not in_range:
        return None, None, alt, None

    # The Python SimConnect package requests this SimVar in radians even though
    # its name contains DEGREES; the rest of the application uses degrees.
    if hdg is not None:
        hdg = math.degrees(hdg) % 360.0
    return lat, lon, alt, hdg


def normalize_airport_icao(value):
    """Return a normalized four-character ICAO code, or an empty string."""
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="ignore")
    code = str(value or "").strip().upper()
    return code if re.fullmatch(r"[A-Z0-9]{4}", code) else ""


def parse_sim_bool(value):
    """Parse SimConnect bool-like values without treating unknown as False."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="ignore")
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return None


def get_player_airport_icao(sm):
    """Read the current airport from SimConnect, independent of live ADS-B."""
    if PLAYER_AIRPORT_ICAO:
        return normalize_airport_icao(PLAYER_AIRPORT_ICAO)
    try:
        aq = _player_aircraft_requests(sm)
    except Exception:
        return ""
    for simvar in ("ATC RUNWAY AIRPORT ICAO", "ATC CURRENT AIRPORT"):
        try:
            code = normalize_airport_icao(aq.get(simvar))
        except Exception:
            code = ""
        if code:
            return code
    return ""


def get_player_on_ground(sm):
    """Prefer MSFS's on-ground SimVar; use altitude/speed only as fallback."""
    try:
        aq = _player_aircraft_requests(sm)
    except Exception:
        return False

    try:
        on_ground = parse_sim_bool(aq.get("SIM_ON_GROUND"))
    except Exception:
        on_ground = None
    if on_ground is not None:
        return on_ground

    try:
        altitude = _finite_simvar(aq.get("PLANE_ALTITUDE"))  # feet
        ground_altitude_m = _finite_simvar(aq.get("GROUND_ALTITUDE"))  # meters
        ground_speed = _finite_simvar(aq.get("GROUND_VELOCITY"))  # knots
        if None in (altitude, ground_altitude_m, ground_speed):
            return False
        ground_altitude_ft = ground_altitude_m * 3.28084
        return abs(altitude - ground_altitude_ft) <= 25 and ground_speed <= 5
    except Exception:
        return False


class _ParkedFillerAircraft:
    """Small object used only to track a synthetic parked SimConnect object."""

    def __init__(self, tail):
        self.callsign = tail
        self.ai_id = None
        self.spawn_confirmed = False
        self.is_synthetic = True


class ParkedFillerController:
    """Best-effort static parking filler, kept separate from live traffic."""

    def __init__(self, spawn_mgr, max_aircraft=MAX_PARKED_FILLERS,
                 aircraft_title=PARKED_FILLER_MODEL, gate_sync_reader=None):
        self.spawn_mgr = spawn_mgr
        self.gate_sync_reader = gate_sync_reader
        self.max_aircraft = max(0, int(max_aircraft))
        self.aircraft_title = aircraft_title
        self.airport_icao = ""
        self.spawned_count = 0
        self.in_flight = False
        self.exhausted = False
        self.stopped = False
        self._generation = 0
        self._next_index = 1
        self._active = []
        self._pending_aircraft = None
        self._blocked_by_gate_sync = False
        self._results = queue.Queue()
        self._lock = threading.Lock()

    def set_airport(self, airport_icao):
        airport = normalize_airport_icao(airport_icao)
        if airport == self.airport_icao:
            return

        with self._lock:
            if self.stopped:
                return
            self._generation += 1
            generation = self._generation
            previous = self.airport_icao
            self.airport_icao = airport
            self.in_flight = False
            self.exhausted = False
            self.spawned_count = 0
            self._next_index = 1
            pending, self._pending_aircraft = self._pending_aircraft, None
            self._blocked_by_gate_sync = False
            active, self._active = self._active, []

        if pending is not None:
            self._cancel_spawn(pending, "airport_changed")
        self._remove_active_aircraft(active)
        if previous or airport:
            print(f"[Parking filler] Airport changed: {previous or '-'} -> {airport or '-'} "
                  f"(generation {generation})")

    def _cancel_spawn(self, aircraft, reason):
        cancel = getattr(self.spawn_mgr, "cancel_queued_spawn", None)
        if callable(cancel):
            try:
                cancel(aircraft, reason=reason)
            except Exception as exc:
                log_action("msfs.parked_filler_cancel_failed",
                           callsign=getattr(aircraft, "callsign", None),
                           reason=reason, error=str(exc))

    def _remove_active_aircraft(self, aircraft_list):
        for aircraft in aircraft_list:
            if aircraft.ai_id is None:
                continue
            try:
                self.spawn_mgr.remove_aircraft(aircraft.ai_id)
            except Exception as exc:
                log_action("msfs.parked_filler_remove_failed",
                           callsign=aircraft.callsign,
                           object_id=aircraft.ai_id, error=str(exc))

    def _sync_gate_sync_block(self):
        reader = self.gate_sync_reader
        if reader is None or not self.airport_icao:
            return
        blocked = reader.has_active_gates(self.airport_icao)
        if blocked == self._blocked_by_gate_sync:
            return

        with self._lock:
            if self.stopped or blocked == self._blocked_by_gate_sync:
                return
            self._generation += 1
            generation = self._generation
            self._blocked_by_gate_sync = blocked
            self.in_flight = False
            self.exhausted = blocked
            self.spawned_count = 0
            self._next_index = 1
            pending, self._pending_aircraft = self._pending_aircraft, None
            active, self._active = self._active, []

        if pending is not None:
            self._cancel_spawn(pending, "reserved_gate_sync")
        self._remove_active_aircraft(active)

        gate_count = len(reader.gates_for_airport(self.airport_icao)) if blocked else 0
        log_action("msfs.parked_filler_gate_sync_state",
                   airport=self.airport_icao, blocked=blocked,
                   protected_gate_count=gate_count, generation=generation)
        if blocked:
            print(f"[Parking filler] Paused at {self.airport_icao}: "
                  f"{gate_count} GateSync gate(s) must stay clear")
        else:
            print(f"[Parking filler] Resumed at {self.airport_icao}: "
                  "no active GateSync reservations")

    def tick(self, on_ground, lat, lon):
        self._drain_results()
        self._sync_gate_sync_block()
        if (self.stopped or self._blocked_by_gate_sync or not self.airport_icao or not on_ground
                or lat is None or lon is None or self.max_aircraft <= 0
                or self.in_flight or self.exhausted
                or self.spawned_count >= self.max_aircraft):
            return
        if not getattr(self.spawn_mgr, "_has_parked_api", False):
            self.exhausted = True
            print("[Parking filler] SimConnect parked-aircraft API unavailable")
            return

        tail = f"LTUPARK{self._next_index:04d}"[:12]
        self._next_index += 1
        aircraft = _ParkedFillerAircraft(tail)
        generation = self._generation
        self._pending_aircraft = aircraft
        self.in_flight = True

        def on_result(success, reason, generation=generation, aircraft=aircraft):
            with self._lock:
                stale = self.stopped or generation != self._generation
            if stale:
                if success and aircraft.ai_id is not None:
                    self.spawn_mgr.remove_aircraft(aircraft.ai_id)
                return
            self._results.put((generation, aircraft, success, reason))

        try:
            self.spawn_mgr.queue_spawn(
                dummy=aircraft,
                title=self.aircraft_title,
                tail=tail,
                lat=float(lat),
                lon=float(lon),
                alt=0,
                heading=0,
                ground_speed=0,
                spawn_mode="parked",
                airport_icao=self.airport_icao,
                on_result=on_result,
                use_parked_api=True,
                allow_coordinate_fallback=False,
                report_altitude=False,
            )
            print(f"[Parking filler] Requesting {tail} at {self.airport_icao}")
        except Exception as exc:
            self.in_flight = False
            self._pending_aircraft = None
            self.exhausted = True
            print(f"[Parking filler] Spawn request failed: {exc}")

    def _drain_results(self):
        while True:
            try:
                generation, aircraft, success, reason = self._results.get_nowait()
            except queue.Empty:
                return

            with self._lock:
                stale = self.stopped or generation != self._generation
                if self._pending_aircraft is aircraft:
                    self._pending_aircraft = None
            if stale:
                if success and aircraft.ai_id is not None:
                    self.spawn_mgr.remove_aircraft(aircraft.ai_id)
                continue

            self.in_flight = False
            if success:
                self._active.append(aircraft)
                self.spawned_count += 1
                print(f"[Parking filler] Spawned {aircraft.callsign} "
                      f"({self.spawned_count}/{self.max_aircraft})")
                if self.spawned_count >= self.max_aircraft:
                    print("[Parking filler] Configured safety cap reached")
            else:
                self.exhausted = True
                print("[Parking filler] Filling stopped after a parked-aircraft spawn failed "
                      f"at {self.airport_icao}: {reason or 'no further details'}")

    def stop(self):
        with self._lock:
            if self.stopped:
                return
            self.stopped = True
            self._generation += 1
            self.in_flight = False
            pending, self._pending_aircraft = self._pending_aircraft, None
            active, self._active = self._active, []
        if pending is not None:
            self._cancel_spawn(pending, "controller_stopped")
        self._remove_active_aircraft(active)


class DummyAircraft:
    STATE_PARKED = "parked"
    STATE_DEPARTING = "departing"
    STATE_AIRBORNE = "airborne"
    STATE_ARRIVAL_TAXIWAY = "arrival_taxiway"

    def __init__(self, sm, aircraft_title, info, route=None, spawn_mode="airborne",
                 airport_icao="", use_parked_api=None):
        self.sm = sm
        self.spawn_mgr = getattr(sm, "_spawn_manager", None)
        self.aircraft_title = aircraft_title
        self.callsign = info["call"] or "NXXXX"
        self.hex_code = _normalize_aircraft_hex(info.get("hex"))
        self.route = route
        self.state = spawn_mode if spawn_mode == self.STATE_PARKED else self.STATE_AIRBORNE
        self.report_altitude = True
        self.transponder_mode_active = False
        self._next_transponder_attempt = 0.0
        self.spawn_failure_reason = None
        self.use_parked_api = use_parked_api
        # Only confirmed arrivals opt into OnGround position writes. Normal
        # live traffic remains under the existing airborne interpolation path.
        self.on_ground = False
        self.airport_icao = (airport_icao or "").upper()
        now = time.monotonic()
        self.parked_since = now if self.state == self.STATE_PARKED else None

        self.current_lat, self.current_lon = _validated_coordinates(
            info["lat"], info["lon"]
        )
        initial_alt = _numeric_alt(info.get("alt_geom") or info.get("alt_baro"))
        self.current_alt = initial_alt
        self.target_lat = self.current_lat
        self.target_lon = self.current_lon
        self.target_alt = initial_alt

        if route and route.get("dest_lat") is not None:
            self.dest_lat = route["dest_lat"]
            self.dest_lon = route["dest_lon"]
            self.dest_icao = route.get("dest_icao", "")
            self.cruise_alt = max(25000.0, self.current_alt)
        else:
            self.dest_lat = None
            self.dest_lon = None
            self.dest_icao = ""
            self.cruise_alt = max(10000.0, self.current_alt)

        self.track = _finite_float(info.get("track"))
        if self.track is not None:
            self.track %= 360.0
        elif self.dest_lat is not None and self.dest_lon is not None:
            self.track = self._heading_to(self.dest_lat, self.dest_lon)
        self.gs = max(0.0, min(
            AI_MAX_GROUND_SPEED_KT, _finite_float(info.get("gs"), 0.0) or 0.0
        ))
        self.rate = max(-AI_MAX_VERTICAL_RATE_FPM, min(
            AI_MAX_VERTICAL_RATE_FPM,
            _finite_float(info.get("baro_rate"), 0.0) or 0.0,
        ))
        self.current_heading = self.track if self.track is not None else 0.0
        self.current_bank = 0.0
        self.current_pitch = 0.0
        raw_alt = info.get("alt_geom") or info.get("alt_baro")
        self._altitude_report_is_ground = (raw_alt == "ground" or initial_alt <= 0.0)
        self._departure_altitude_inferred = False
        self.last_seen = _position_sample_time(info, now)
        self._last_seen_pos = _finite_float(info.get("seen_pos"))
        if self._last_seen_pos is not None and self._last_seen_pos < 0.0:
            self._last_seen_pos = None
        self._last_sample_signature = _sample_signature(info)
        self._last_motion_at = now
        self._currently_predicting = False
        self._reacquire_until = 0.0
        self.ai_id = None
        self.spawn_confirmed = False
        self.arrival_taxiway_started_at = None
        self.arrival_taxiway_remove_at = None
        self.arrival_taxiway_airport = ""
        self.arrival_taxiway_landing_position = None
        self.arrival_taxiway_landing_altitude = None
        self.arrival_taxiway_landing_estimate_altitude = None
        self.arrival_taxiway_landing_altitude_source = "simconnect_ground_altitude_unavailable"
        self.arrival_taxiway_touchdown_grounded = False
        self.arrival_taxiway_touchdown_probe_positioned = False
        self.arrival_taxiway_ground_query_attempts = 0
        self.arrival_taxiway_touchdown_set_attempts = 0
        self.arrival_taxiway_grounding_failed = False
        self.arrival_taxiway_touchdown_retry_at = 0.0
        self.arrival_taxiway_ground_failure_logged = False
        self.arrival_taxiway_target_probe_positioned = False
        self.arrival_taxiway_target_ground_query_attempts = 0
        self.arrival_taxiway_target = None
        self.arrival_taxiway_lookup_complete = False
        self.arrival_taxiway_move_attempts = 0
        self.arrival_taxiway_remove_attempts = 0
        self.arrival_taxiway_retry_at = 0.0

        if self.spawn_mgr is None:
            print(f"[Dummy ERROR] No spawn manager for {self.callsign}")
            return

        self.spawn_mgr.queue_spawn(
            dummy=self, title=self.aircraft_title,
            tail=info.get("reg") or self.callsign,
            lat=self.current_lat, lon=self.current_lon, alt=self.current_alt,
            heading=self.current_heading, ground_speed=self.gs,
            spawn_mode=self.state if self.state == self.STATE_PARKED else "airborne",
            airport_icao=self.airport_icao,
            source_dst_nm=info.get("dst_nm"),
            use_parked_api=self.use_parked_api,
            allow_coordinate_fallback=True,
            report_altitude=self.report_altitude,
            on_result=self._on_spawn_result,
        )

    def _on_spawn_result(self, success, reason):
        self.spawn_failure_reason = None if success else str(reason or "spawn failed")

    def _enable_altitude_reporting(self, force=False):
        """Apply Mode C/ALT, retrying only when SimConnect rejects the write."""
        if not self.report_altitude or self.ai_id is None or self.spawn_mgr is None:
            return False

        now = time.monotonic()
        if not force and now < self._next_transponder_attempt:
            return self.transponder_mode_active

        setter = getattr(self.spawn_mgr, "set_aircraft_transponder_altitude", None)
        if not callable(setter):
            self.transponder_mode_active = False
            self._next_transponder_attempt = now + 1.0
            return False

        self.transponder_mode_active = bool(setter(self.ai_id, self.callsign))
        retry_delay = (AI_TRANSPONDER_REASSERT_SEC
                       if self.transponder_mode_active else 1.0)
        self._next_transponder_attempt = now + retry_delay
        return self.transponder_mode_active

    def begin_arrival_taxiway(self, airport_icao, info):
        """Latch a confirmed arriving touchdown for the taxiway/despawn phase."""
        if self.state in (self.STATE_PARKED, self.STATE_DEPARTING,
                          self.STATE_ARRIVAL_TAXIWAY):
            return False
        if not is_explicitly_on_ground(info):
            return False
        airport = normalize_airport_icao(airport_icao)
        if not airport:
            log_action("msfs.arrival_taxiway_skipped", callsign=self.callsign,
                       reason="missing_destination_icao")
            return False
        try:
            lat, lon = _validated_coordinates(info.get("lat"), info.get("lon"))
        except (AttributeError, ValueError):
            return False

        now = time.monotonic()
        self.state = self.STATE_ARRIVAL_TAXIWAY
        self.arrival_taxiway_started_at = now
        self.arrival_taxiway_remove_at = None
        self.arrival_taxiway_airport = airport
        self.arrival_taxiway_landing_position = (lat, lon)
        probe_altitude = self.current_alt
        for key in ("alt_geom", "alt_baro"):
            value = _finite_float(info.get(key))
            if value is not None and value > 0.0:
                probe_altitude = value
                break
        self.arrival_taxiway_landing_estimate_altitude = max(
            ARRIVAL_GROUND_ALTITUDE_MIN_FT,
            min(60000.0, probe_altitude),
        )
        # ADS-B and the previous SimConnect position are only temporary probe
        # heights; the final landing altitude must come from MSFS itself.
        self.arrival_taxiway_landing_altitude = None
        self.arrival_taxiway_landing_altitude_source = (
            "simconnect_ground_altitude_unavailable"
        )
        self.on_ground = False
        self.arrival_taxiway_touchdown_grounded = False
        self.arrival_taxiway_touchdown_probe_positioned = False
        self.arrival_taxiway_ground_query_attempts = 0
        self.arrival_taxiway_touchdown_set_attempts = 0
        self.arrival_taxiway_grounding_failed = False
        self.arrival_taxiway_touchdown_retry_at = now
        self.arrival_taxiway_ground_failure_logged = False
        self.arrival_taxiway_target_probe_positioned = False
        self.arrival_taxiway_target_ground_query_attempts = 0
        self.arrival_taxiway_target = None
        self.arrival_taxiway_lookup_complete = False
        self.arrival_taxiway_move_attempts = 0
        self.arrival_taxiway_remove_attempts = 0
        self.arrival_taxiway_retry_at = now
        log_action("msfs.arrival_touchdown_confirmed", callsign=self.callsign,
                   airport=airport, latitude=lat, longitude=lon,
                   explicit_on_ground=True)
        print(f"[Arrival] {self.callsign} landed at {airport}; looking up local taxiways")
        if self.ai_id is not None:
            self._set_arrival_touchdown_ground(now=now)
        return True

    def _query_msfs_ground_altitude(self, lat, lon):
        """Return a measured terrain height; never substitute ADS-B or BGL data."""
        query = getattr(self.spawn_mgr, "query_ground_altitude_ft", None)
        if not callable(query) or self.ai_id is None:
            return None
        try:
            altitude = query(
                self.ai_id, lat, lon,
                timeout=ARRIVAL_GROUND_QUERY_TIMEOUT_SEC,
            )
        except Exception as exc:
            log_action("msfs.arrival_ground_altitude_query_error",
                       callsign=self.callsign, airport=self.arrival_taxiway_airport,
                       object_id=self.ai_id, error=str(exc))
            return None
        altitude = _finite_float(altitude)
        if (altitude is None
                or not ARRIVAL_GROUND_ALTITUDE_MIN_FT <= altitude
                <= ARRIVAL_GROUND_ALTITUDE_MAX_FT):
            return None
        return altitude

    def _set_arrival_touchdown_ground(self, now=None):
        """Probe the touchdown point, then place the AI at MSFS's measured terrain height."""
        if self.arrival_taxiway_touchdown_grounded:
            return True
        if self.ai_id is None or self.spawn_mgr is None:
            return False
        now = time.monotonic() if now is None else float(now)
        if now < self.arrival_taxiway_touchdown_retry_at:
            return False
        lat, lon = self.arrival_taxiway_landing_position
        heading = (self.track if self.track is not None else self.current_heading) % 360.0

        if not self.arrival_taxiway_touchdown_probe_positioned:
            try:
                moved = bool(self.spawn_mgr.set_aircraft_position(
                    self.ai_id, lat, lon,
                    self.arrival_taxiway_landing_estimate_altitude, heading,
                    ground_speed=0.0, pitch=0.0, bank=0.0, on_ground=True,
                ))
            except Exception as exc:
                moved = False
                error = str(exc)
            else:
                error = ""
            if not moved:
                self.arrival_taxiway_touchdown_set_attempts += 1
                if not self.arrival_taxiway_ground_failure_logged:
                    log_action("msfs.arrival_touchdown_probe_set_failed",
                               callsign=self.callsign,
                               airport=self.arrival_taxiway_airport,
                               object_id=self.ai_id,
                               error=error or "SimConnect rejected position")
                    self.arrival_taxiway_ground_failure_logged = True
                if (self.arrival_taxiway_touchdown_set_attempts
                        >= ARRIVAL_GROUND_QUERY_RETRIES):
                    self.arrival_taxiway_grounding_failed = True
                    log_action("msfs.arrival_touchdown_probe_set_exhausted",
                               callsign=self.callsign,
                               airport=self.arrival_taxiway_airport,
                               object_id=self.ai_id,
                               attempts=self.arrival_taxiway_touchdown_set_attempts,
                               outcome="despawn_without_unverified_placement")
                self.arrival_taxiway_touchdown_retry_at = now + 1.0
                return False
            self.arrival_taxiway_touchdown_probe_positioned = True
            self.current_lat = self.target_lat = lat
            self.current_lon = self.target_lon = lon
            self.current_alt = self.target_alt = (
                self.arrival_taxiway_landing_estimate_altitude
            )
            self.current_heading = heading
            self.current_pitch = self.current_bank = 0.0
            self.gs = 0.0
            self.on_ground = True

        if self.arrival_taxiway_landing_altitude is None:
            self.arrival_taxiway_ground_query_attempts += 1
            altitude = self._query_msfs_ground_altitude(lat, lon)
            if altitude is None:
                if not self.arrival_taxiway_ground_failure_logged:
                    log_action("msfs.arrival_touchdown_ground_altitude_unavailable",
                               callsign=self.callsign,
                               airport=self.arrival_taxiway_airport,
                               object_id=self.ai_id,
                               attempt=self.arrival_taxiway_ground_query_attempts)
                    self.arrival_taxiway_ground_failure_logged = True
                if (self.arrival_taxiway_ground_query_attempts
                        >= ARRIVAL_GROUND_QUERY_RETRIES):
                    self.arrival_taxiway_grounding_failed = True
                    log_action("msfs.arrival_touchdown_ground_altitude_failed",
                               callsign=self.callsign,
                               airport=self.arrival_taxiway_airport,
                               object_id=self.ai_id,
                               attempts=self.arrival_taxiway_ground_query_attempts,
                               outcome="despawn_without_unverified_placement")
                self.arrival_taxiway_touchdown_retry_at = now + 1.0
                return False
            self.arrival_taxiway_landing_altitude = altitude
            self.arrival_taxiway_landing_altitude_source = (
                "simconnect_ground_altitude"
            )

        altitude = self.arrival_taxiway_landing_altitude
        try:
            moved = bool(self.spawn_mgr.set_aircraft_position(
                self.ai_id, lat, lon, altitude, heading,
                ground_speed=0.0, pitch=0.0, bank=0.0, on_ground=True,
            ))
        except Exception as exc:
            moved = False
            error = str(exc)
        else:
            error = ""

        if not moved:
            self.arrival_taxiway_touchdown_set_attempts += 1
            if not self.arrival_taxiway_ground_failure_logged:
                log_action("msfs.arrival_touchdown_ground_set_failed",
                           callsign=self.callsign, airport=self.arrival_taxiway_airport,
                           object_id=self.ai_id, error=error or "SimConnect rejected position")
                self.arrival_taxiway_ground_failure_logged = True
            if (self.arrival_taxiway_touchdown_set_attempts
                    >= ARRIVAL_GROUND_QUERY_RETRIES):
                self.arrival_taxiway_grounding_failed = True
                log_action("msfs.arrival_touchdown_ground_set_exhausted",
                           callsign=self.callsign,
                           airport=self.arrival_taxiway_airport,
                           object_id=self.ai_id,
                           attempts=self.arrival_taxiway_touchdown_set_attempts,
                           outcome="despawn_without_unverified_placement")
            self.arrival_taxiway_touchdown_retry_at = now + 1.0
            return False

        self.current_lat = self.target_lat = lat
        self.current_lon = self.target_lon = lon
        self.current_alt = self.target_alt = altitude
        self.current_heading = heading
        self.current_pitch = self.current_bank = 0.0
        self.gs = 0.0
        self.on_ground = True
        self.arrival_taxiway_touchdown_grounded = True
        log_action("msfs.arrival_touchdown_grounded", callsign=self.callsign,
                   airport=self.arrival_taxiway_airport,
                   latitude=lat, longitude=lon, altitude_ft=altitude,
                   altitude_source=self.arrival_taxiway_landing_altitude_source,
                   object_id=self.ai_id, on_ground=True)
        return True

    def _restore_verified_touchdown(self, now, reason):
        """Keep the aircraft at its verified touchdown if taxiway height is unknown."""
        if self.ai_id is None or self.arrival_taxiway_landing_altitude is None:
            return False
        lat, lon = self.arrival_taxiway_landing_position
        heading = (self.track if self.track is not None else self.current_heading) % 360.0
        try:
            restored = bool(self.spawn_mgr.set_aircraft_position(
                self.ai_id, lat, lon, self.arrival_taxiway_landing_altitude,
                heading, ground_speed=0.0, pitch=0.0, bank=0.0,
                on_ground=True,
            ))
        except Exception as exc:
            restored = False
            error = str(exc)
        else:
            error = ""
        if not restored:
            log_action("msfs.arrival_touchdown_restore_failed",
                       callsign=self.callsign,
                       airport=self.arrival_taxiway_airport,
                       object_id=self.ai_id, reason=reason,
                       error=error or "SimConnect rejected position")
            return False
        self.current_lat = self.target_lat = lat
        self.current_lon = self.target_lon = lon
        self.current_alt = self.target_alt = self.arrival_taxiway_landing_altitude
        self.current_heading = heading
        self.current_pitch = self.current_bank = 0.0
        self.gs = 0.0
        self.on_ground = True
        self.arrival_taxiway_remove_at = now + ARRIVAL_TAXIWAY_DWELL_SEC
        log_action("msfs.arrival_taxiway_ground_height_unavailable",
                   callsign=self.callsign,
                   airport=self.arrival_taxiway_airport,
                   object_id=self.ai_id, reason=reason,
                   outcome="restored_verified_touchdown")
        return True

    def process_arrival_taxiway(self, taxiway_index, now=None):
        """Move a confirmed arrival onto a local taxiway, then signal removal."""
        if self.state != self.STATE_ARRIVAL_TAXIWAY:
            return False
        now = time.monotonic() if now is None else float(now)
        started = (self.arrival_taxiway_started_at
                   if self.arrival_taxiway_started_at is not None else now)
        elapsed = max(0.0, now - started)

        if self.arrival_taxiway_remove_at is not None:
            return now >= self.arrival_taxiway_remove_at

        if self.ai_id is not None and not self.arrival_taxiway_touchdown_grounded:
            if self.arrival_taxiway_grounding_failed:
                return True
            if not self._set_arrival_touchdown_ground(now=now):
                return self.arrival_taxiway_grounding_failed

        if not self.arrival_taxiway_lookup_complete:
            lookup_error = None
            try:
                if taxiway_index is None:
                    self.arrival_taxiway_lookup_complete = True
                    reason = "scenery_index_unavailable"
                else:
                    lat, lon = self.arrival_taxiway_landing_position
                    self.arrival_taxiway_target = taxiway_index.find_nearest(
                        self.arrival_taxiway_airport, lat, lon,
                        heading_deg=(self.track if self.track is not None
                                     else self.current_heading),
                    )
                    if self.arrival_taxiway_target is not None:
                        self.arrival_taxiway_lookup_complete = True
                        reason = ""
                    else:
                        status = taxiway_index.status(self.arrival_taxiway_airport)
                        if status == "loading" and elapsed < ARRIVAL_SCENERY_WAIT_SEC:
                            if not self.arrival_taxiway_touchdown_grounded:
                                self._set_arrival_touchdown_ground(now=now)
                            return False
                        self.arrival_taxiway_lookup_complete = True
                        reason = ("scenery_scan_timeout" if status == "loading"
                                  else "taxiway_layout_not_found")
            except Exception as exc:
                self.arrival_taxiway_lookup_complete = True
                self.arrival_taxiway_target = None
                reason = "scenery_lookup_error"
                lookup_error = str(exc)

            if self.arrival_taxiway_target is None:
                if lookup_error is None and taxiway_index is not None:
                    try:
                        lookup_error = taxiway_index.error(self.arrival_taxiway_airport)
                    except Exception as exc:
                        lookup_error = str(exc)
                log_action("msfs.arrival_taxiway_not_available",
                           callsign=self.callsign, airport=self.arrival_taxiway_airport,
                           reason=reason, error=lookup_error)
                print(f"[Arrival] No local taxiway found for {self.callsign} at "
                      f"{self.arrival_taxiway_airport}; removing at touchdown position")

        if self.ai_id is None:
            spawn_timeout = getattr(AISpawnManager, "SPAWN_TIMEOUT_SEC", 20.0) + 5.0
            if elapsed < spawn_timeout:
                return False
            cancel_spawn = getattr(self.spawn_mgr, "cancel_queued_spawn", None)
            if callable(cancel_spawn):
                cancel_spawn(self, reason="arrival_landed_before_spawn_assignment")
            log_action("msfs.arrival_taxiway_not_available",
                       callsign=self.callsign, airport=self.arrival_taxiway_airport,
                       reason="simconnect_object_not_assigned")
            return True

        target = self.arrival_taxiway_target
        if target is None:
            return True
        if now < self.arrival_taxiway_retry_at:
            return False
        if not self.arrival_taxiway_target_probe_positioned:
            if self.arrival_taxiway_move_attempts >= ARRIVAL_TAXIWAY_MOVE_RETRIES:
                log_action("msfs.arrival_taxiway_move_failed",
                           callsign=self.callsign,
                           airport=self.arrival_taxiway_airport,
                           attempts=self.arrival_taxiway_move_attempts)
                return True

            self.arrival_taxiway_move_attempts += 1
            try:
                moved = self.spawn_mgr.set_aircraft_position(
                    self.ai_id, target.latitude, target.longitude,
                    target.elevation_ft, target.heading_deg,
                    ground_speed=0, pitch=0, bank=0, on_ground=True,
                )
            except Exception as exc:
                moved = False
                log_action("msfs.arrival_taxiway_move_error", callsign=self.callsign,
                           airport=self.arrival_taxiway_airport, error=str(exc),
                           attempt=self.arrival_taxiway_move_attempts)

            if not moved:
                self.arrival_taxiway_retry_at = now + 1.0
                if self.arrival_taxiway_move_attempts >= ARRIVAL_TAXIWAY_MOVE_RETRIES:
                    log_action("msfs.arrival_taxiway_move_failed",
                               callsign=self.callsign,
                               airport=self.arrival_taxiway_airport,
                               attempts=self.arrival_taxiway_move_attempts)
                    return True
                return False
            self.arrival_taxiway_target_probe_positioned = True

        taxiway_altitude = self._query_msfs_ground_altitude(
            target.latitude, target.longitude
        )
        if taxiway_altitude is None:
            self.arrival_taxiway_target_ground_query_attempts += 1
            log_action("msfs.arrival_taxiway_ground_altitude_unavailable",
                       callsign=self.callsign,
                       airport=self.arrival_taxiway_airport,
                       object_id=self.ai_id,
                       attempt=self.arrival_taxiway_target_ground_query_attempts)
            if (self.arrival_taxiway_target_ground_query_attempts
                    < ARRIVAL_GROUND_QUERY_RETRIES):
                self.arrival_taxiway_retry_at = now + 1.0
                return False
            if self._restore_verified_touchdown(
                    now, "taxiway_ground_altitude_unavailable"):
                return False
            return True

        try:
            positioned = self.spawn_mgr.set_aircraft_position(
                self.ai_id, target.latitude, target.longitude,
                taxiway_altitude, target.heading_deg,
                ground_speed=0, pitch=0, bank=0, on_ground=True,
            )
        except Exception as exc:
            positioned = False
            log_action("msfs.arrival_taxiway_ground_set_error",
                       callsign=self.callsign,
                       airport=self.arrival_taxiway_airport, error=str(exc),
                       altitude_ft=taxiway_altitude)

        if not positioned:
            if self._restore_verified_touchdown(now, "taxiway_ground_set_failed"):
                return False
            return True

        self.current_lat, self.current_lon = target.latitude, target.longitude
        self.current_alt = self.target_alt = taxiway_altitude
        self.current_heading = target.heading_deg % 360.0
        self.current_pitch = self.current_bank = 0.0
        self.gs = 0.0
        self.on_ground = True
        self.arrival_taxiway_remove_at = now + ARRIVAL_TAXIWAY_DWELL_SEC
        log_action("msfs.arrival_taxiway_positioned", callsign=self.callsign,
                   airport=self.arrival_taxiway_airport,
                   latitude=target.latitude, longitude=target.longitude,
                   heading=target.heading_deg, distance_m=target.distance_m,
                   altitude_ft=taxiway_altitude,
                   altitude_source="simconnect_ground_altitude",
                   layout_elevation_ft=target.elevation_ft,
                   remove_after_sec=ARRIVAL_TAXIWAY_DWELL_SEC)
        print(f"[Arrival] {self.callsign} moved to a taxiway at "
              f"{self.arrival_taxiway_airport}; removing shortly")
        return False

    def update_target(self, info, route=None):
        if self.state == self.STATE_ARRIVAL_TAXIWAY:
            return False
        if route:
            self.route = route
            if route.get("dest_lat") is not None:
                self.dest_lat = route["dest_lat"]
                self.dest_lon = route["dest_lon"]
                self.dest_icao = route.get("dest_icao", self.dest_icao)

        signature = _sample_signature(info)
        if signature == self._last_sample_signature:
            # Route discovery can happen independently of ADS-B updates. Do not
            # let an unchanged position row keep a now-routed aircraft parked.
            if self.state == self.STATE_PARKED and self._should_depart():
                self._begin_departure()
                return True
            return False
        now = time.monotonic()
        sample_at = _position_sample_time(info, now)
        try:
            lat, lon = _validated_coordinates(info.get("lat"), info.get("lon"))
        except ValueError:
            return False

        position_timestamp = _finite_float(info.get("time_position"))
        seen_pos = _finite_float(info.get("seen_pos"))
        current_seen_pos = (seen_pos if seen_pos is not None and seen_pos >= 0.0
                            else None)
        has_absolute_position_time = (
            position_timestamp is not None and position_timestamp > 0.0
        )
        seen_pos_reset = (
            current_seen_pos is not None and self._last_seen_pos is not None
            and current_seen_pos < self._last_seen_pos - 0.25
        )
        position_delta_km = _haversine_km(
            self.target_lat, self.target_lon, lat, lon
        )
        position_changed = position_delta_km > 0.001
        has_new_position_time = has_absolute_position_time or seen_pos_reset
        if (not position_changed and not has_new_position_time
                and self.state != self.STATE_PARKED):
            # Cached feeds may repeat a frozen `seen_pos`, while other fields
            # keep changing. Do not treat that as a fresh position and reset
            # the prediction clock, or an old coordinate can pull the AI back.
            self._last_seen_pos = current_seen_pos
            self._last_sample_signature = signature
            return False
        # A changing message counter can still describe an older cached point.
        # Only advance the motion state for a genuinely newer position sample.
        if sample_at <= self.last_seen + 0.05:
            self._last_seen_pos = current_seen_pos
            return False
        gap = max(0.0, now - self.last_seen)
        was_predicting = self._currently_predicting or (
            gap >= AI_DATA_STALE_SEC and self._can_dead_reckon()
        )
        if has_new_position_time and not position_changed:
            # Coordinate rounding can leave successive real fixes identical.
            # Continue the existing path to that fix time instead of snapping
            # back to the repeated rounded coordinate.
            lat, lon, _ = self._target_at(sample_at)

        self.target_lat, self.target_lon = lat, lon
        raw_alt = info.get("alt_geom") or info.get("alt_baro")
        new_alt = _numeric_alt(raw_alt)
        if new_alt > 0.0 or self.state == self.STATE_PARKED or self.target_alt <= 0.0:
            self.target_alt = new_alt
        self._altitude_report_is_ground = (raw_alt == "ground" or new_alt <= 0.0)

        new_track = _finite_float(info.get("track"))
        if new_track is not None:
            self.track = new_track % 360.0
        elif self.track is None and self.dest_lat is not None and self.dest_lon is not None:
            self.track = self._heading_to(self.dest_lat, self.dest_lon)

        new_speed = _finite_float(info.get("gs"))
        if new_speed is not None and 0.0 <= new_speed <= AI_MAX_GROUND_SPEED_KT:
            self.gs = new_speed
        new_rate = _finite_float(info.get("baro_rate"))
        if new_rate is not None:
            self.rate = max(-AI_MAX_VERTICAL_RATE_FPM,
                            min(AI_MAX_VERTICAL_RATE_FPM, new_rate))

        self.last_seen = max(self.last_seen, sample_at)
        self._last_seen_pos = current_seen_pos
        self._last_sample_signature = signature
        if was_predicting:
            self._reacquire_until = now + AI_REACQUIRE_SMOOTHING_SEC
        self._currently_predicting = False

        if self.state == self.STATE_PARKED and self._should_depart():
            self._begin_departure()
        return True

    def _should_depart(self):
        if not self.route or self.dest_lat is None:
            return False
        if self.gs >= PARKED_DEPART_GS:
            return True
        return self.rate > 200.0

    def _begin_departure(self):
        self.state = self.STATE_DEPARTING
        self._departure_altitude_inferred = self._altitude_report_is_ground
        self._enable_altitude_reporting(force=True)
        if self._departure_altitude_inferred:
            self.target_alt = max(0.0, self.current_alt)
            self.rate = max(self.rate, AI_DEPARTURE_CLIMB_RATE_FPM)
        if self.track is None and self.dest_lat is not None and self.dest_lon is not None:
            self.track = self._heading_to(self.dest_lat, self.dest_lon)
        print(f"[Traffic] {self.callsign} departing {self.airport_icao} "
              f"-> {self.dest_icao or 'destination'}")

    def _heading_to(self, lat, lon):
        dlon = math.radians(float(lon) - self.current_lon)
        lat1 = math.radians(self.current_lat)
        lat2 = math.radians(float(lat))
        y = math.sin(dlon) * math.cos(lat2)
        x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
        return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0

    def _can_dead_reckon(self):
        if (self.state == self.STATE_PARKED or self.on_ground
                or max(self.target_alt, self.current_alt) <= AI_PREDICTION_MIN_ALT_FT
                or self.track is None or not 0.0 < self.gs <= AI_MAX_GROUND_SPEED_KT):
            return False
        try:
            _validated_coordinates(self.target_lat, self.target_lon)
        except ValueError:
            return False
        return True

    def _target_at(self, now):
        age = min(AI_PREDICTION_MAX_SEC, max(0.0, now - self.last_seen))
        lat, lon = self.target_lat, self.target_lon
        alt = self.target_alt
        if self._can_dead_reckon():
            projected = _project_position(lat, lon, self.track, self.gs, age)
            if projected is not None:
                lat, lon = projected
                vertical_rate = max(-AI_MAX_VERTICAL_RATE_FPM,
                                    min(AI_MAX_VERTICAL_RATE_FPM, self.rate))
                alt += vertical_rate * age / 60.0
        return lat, lon, max(0.0, min(60000.0, alt))

    def interpolate_and_update(self):
        if self.ai_id is None or self.spawn_mgr is None:
            return
        if self.state in (self.STATE_PARKED, self.STATE_ARRIVAL_TAXIWAY):
            return

        now = time.monotonic()
        dt = max(0.0, min(AI_MAX_UPDATE_DT_SEC, now - self._last_motion_at))
        self._last_motion_at = now
        if dt <= 0.0:
            return
        if (self.report_altitude
                and (not self.transponder_mode_active
                     or now >= self._next_transponder_attempt)):
            self._enable_altitude_reporting()

        age = max(0.0, now - self.last_seen)
        can_predict = self._can_dead_reckon()
        self._currently_predicting = age > AI_DATA_STALE_SEC and can_predict
        if age > AI_DATA_STALE_SEC and not can_predict:
            return

        if self.state == self.STATE_DEPARTING and self._departure_altitude_inferred:
            climb_rate = max(self.rate, AI_DEPARTURE_CLIMB_RATE_FPM)
            self.target_alt = min(
                self.cruise_alt,
                max(self.target_alt, self.current_alt) + climb_rate * dt / 60.0,
            )

        target_lat, target_lon, target_alt = self._target_at(now)
        if self.state == self.STATE_DEPARTING:
            if self.current_alt >= self.cruise_alt * 0.85 and self.gs > 80.0:
                self.state = self.STATE_AIRBORNE
                self._departure_altitude_inferred = False

        reacquiring = now < self._reacquire_until
        smoothing_sec = (AI_REACQUIRE_SMOOTHING_SEC if reacquiring
                         else AI_POSITION_SMOOTHING_SEC)
        alpha = 1.0 - math.exp(-dt / smoothing_sec)

        distance = _haversine_km(
            self.current_lat, self.current_lon, target_lat, target_lon
        )
        if distance > 1e-6:
            speed_km_sec = max(60.0, self.gs) * 1.852 / 3600.0
            correction_factor = 3.0 if reacquiring else 1.5
            max_step_km = max(0.01, speed_km_sec * dt * correction_factor)
            step_km = min(distance * alpha, max_step_km)
            self.current_lat, self.current_lon = _interpolate_position(
                self.current_lat, self.current_lon, target_lat, target_lon,
                step_km / distance,
            )

        vertical_rate = max(-AI_MAX_VERTICAL_RATE_FPM,
                            min(AI_MAX_VERTICAL_RATE_FPM, self.rate))
        vertical_speed_m_sec = vertical_rate * 0.00508
        ground_speed_m_sec = max(0.0, self.gs) * 0.514444
        target_pitch = math.degrees(math.atan2(
            vertical_speed_m_sec, max(20.0, ground_speed_m_sec)
        ))
        target_pitch = max(-AI_MAX_PITCH_DEG,
                           min(AI_MAX_PITCH_DEG, target_pitch))
        attitude_alpha = 1.0 - math.exp(-dt / 0.7)
        self.current_pitch += (target_pitch - self.current_pitch) * attitude_alpha

        target_heading = self.track
        if target_heading is None and self.dest_lat is not None and self.dest_lon is not None:
            target_heading = self._heading_to(self.dest_lat, self.dest_lon)
        if target_heading is None:
            target_heading = self.current_heading
        heading_change = _angle_delta(self.current_heading, target_heading)
        turn_step = max(-AI_MAX_TURN_RATE_DEG_SEC * dt,
                        min(AI_MAX_TURN_RATE_DEG_SEC * dt, heading_change))
        self.current_heading = (self.current_heading + turn_step) % 360.0
        turn_rate_rad_sec = math.radians(turn_step / dt)
        target_bank = math.degrees(math.atan2(
            ground_speed_m_sec * turn_rate_rad_sec, 9.80665
        ))
        target_bank = max(-AI_MAX_BANK_DEG, min(AI_MAX_BANK_DEG, target_bank))
        self.current_bank += (target_bank - self.current_bank) * attitude_alpha

        altitude_error = target_alt - self.current_alt
        vertical_limit_fpm = max(1200.0, abs(vertical_rate))
        if reacquiring:
            vertical_limit_fpm = max(vertical_limit_fpm, 3600.0)
        max_altitude_step = vertical_limit_fpm * dt / 60.0
        altitude_step = max(-max_altitude_step,
                            min(max_altitude_step, altitude_error * alpha))
        self.current_alt = max(0.0, min(60000.0, self.current_alt + altitude_step))

        # This path is airborne-only; confirmed arrivals bypass it and are
        # grounded at a measured MSFS surface height in the arrival handler.
        if not self.spawn_mgr.set_aircraft_position(
            self.ai_id, self.current_lat, self.current_lon, self.current_alt,
            self.current_heading, ground_speed=self.gs,
            pitch=self.current_pitch, bank=self.current_bank,
            on_ground=self.on_ground,
        ):
            print(f"[Dummy ERROR] Update failed ({self.callsign})")

    def should_despawn(self, timeout=30):
        if self.state == self.STATE_ARRIVAL_TAXIWAY:
            return False
        now = time.monotonic()
        if self.state == self.STATE_PARKED and self.parked_since is not None:
            if (now - self.parked_since) > MAX_PARKED_WAIT_SEC:
                return True
        age = max(0.0, now - self.last_seen)
        if self._can_dead_reckon():
            return age >= AI_PREDICTION_MAX_SEC
        return age > timeout

    def _cancel_pending_spawn(self, reason="dummy_despawned_before_assignment"):
        """Retire a queued/in-flight request before an unassigned dummy is lost."""
        if self.ai_id is not None or self.spawn_mgr is None:
            return "not_pending"
        cancel = getattr(self.spawn_mgr, "cancel_queued_spawn", None)
        if not callable(cancel):
            return "not_pending"
        try:
            return cancel(self, reason=reason)
        except Exception as exc:
            log_action("msfs.ai_spawn_cancel_failed", callsign=self.callsign,
                       reason=reason, error=str(exc))
            return "error"

    def despawn(self):
        if self.ai_id is None:
            self._cancel_pending_spawn()
            return True
        if self.spawn_mgr is None:
            return False
        try:
            removed = bool(self.spawn_mgr.remove_aircraft(self.ai_id))
        except Exception as exc:
            print(f"[Dummy ERROR] Remove failed ({self.callsign}): {exc}")
            return False
        if removed:
            print(f"[Dummy] Removed {self.callsign}")
        else:
            print(f"[Dummy ERROR] Remove failed ({self.callsign})")
        return removed


def _infer_player_airport(plat, plon, traffic, route_cache):
    """Guess player airport ICAO from grounded traffic near the user."""
    if PLAYER_AIRPORT_ICAO:
        return PLAYER_AIRPORT_ICAO

    votes = {}
    for ac in traffic:
        info = parse_adsb(ac)
        if (not is_on_ground(info) or info.get("lat") is None
                or info.get("lon") is None):
            continue
        # Provider ``dst`` can refer to a different query center. Infer the
        # player's airport from these coordinates, not that cached distance.
        dist = _haversine_km(plat, plon, info["lat"], info["lon"])
        if dist > AIRPORT_RADIUS_KM:
            continue
        route = route_cache.get(info["call"])
        if not route:
            continue
        o_icao = route["origin_icao"]
        if airport_near(plat, plon, route.get("origin_lat"), route.get("origin_lon")):
            votes[o_icao] = votes.get(o_icao, 0) + 1

    if not votes:
        return ""
    return max(votes, key=votes.get)


class MsfsAiRunner:
    """Pollt die Spielerposition und steuert optionale AI-Injektion im Hintergrund."""

    def __init__(self, community_directory=None, aircraft_catalog=None,
                 require_aircraft_catalog=False, gate_sync_reader=None):
        self.sm = None
        self._thread = None
        self._stop = None
        self._ai_injection_enabled = threading.Event()
        self._ai_injection_enabled.set()
        self._controls_lock = threading.RLock()
        self._ignored_aircraft_hexes = set()
        self._clear_restart_requested = threading.Event()
        self._last_position_warning = 0.0
        self._position_unavailable_since = None
        self._position_unavailable_diagnostics = None
        self._position_available_reported = False
        self._loop_error_tracker = ErrorStateTracker()
        self.community_directory = community_directory or ""
        self.aircraft_catalog = aircraft_catalog
        self.require_aircraft_catalog = bool(require_aircraft_catalog)
        self.gate_sync_reader = gate_sync_reader or GateSyncReader()
        # Optional callbacks invoked by the worker thread.
        # ``on_own_position`` receives (lat, lon, alt_ft, heading_deg).
        self.on_own_position = None
        # ``on_spawn_center_stalled`` receives a diagnostic dictionary once per
        # stationary episode. The GUI wires it to a Qt signal.
        self.on_spawn_center_stalled = None
        self._spawn_center_anchor = None
        self._spawn_center_stationary_since = None
        self._spawn_center_stall_alerted = False

    def _reset_spawn_center_monitor(self):
        self._spawn_center_anchor = None
        self._spawn_center_stationary_since = None
        self._spawn_center_stall_alerted = False

    def _monitor_spawn_center(self, lat, lon, now=None):
        """Warn once if the MSFS player position (traffic/spawn center) stalls."""
        try:
            center = _validated_coordinates(lat, lon)
        except (TypeError, ValueError, OverflowError):
            self._reset_spawn_center_monitor()
            return False

        now = time.monotonic() if now is None else float(now)
        if not math.isfinite(now):
            self._reset_spawn_center_monitor()
            return False

        if self._spawn_center_anchor is None:
            self._spawn_center_anchor = center
            self._spawn_center_stationary_since = now
            self._spawn_center_stall_alerted = False
            return False

        movement_km = _haversine_km(
            self._spawn_center_anchor[0], self._spawn_center_anchor[1],
            center[0], center[1],
        )
        if movement_km >= SPAWN_CENTER_MOVEMENT_THRESHOLD_KM:
            was_alerted = self._spawn_center_stall_alerted
            stationary_sec = max(
                0.0, now - (self._spawn_center_stationary_since
                            if self._spawn_center_stationary_since is not None else now)
            )
            self._spawn_center_anchor = center
            self._spawn_center_stationary_since = now
            self._spawn_center_stall_alerted = False
            if was_alerted:
                log_action("msfs.spawn_center_movement_resumed",
                           stationary_sec=round(stationary_sec, 1),
                           movement_km=round(movement_km, 3),
                           latitude=round(center[0], 6),
                           longitude=round(center[1], 6))
            return False

        if self._spawn_center_stationary_since is None:
            self._spawn_center_stationary_since = now
            return False
        stationary_sec = max(0.0, now - self._spawn_center_stationary_since)
        if (stationary_sec < SPAWN_CENTER_STALL_SEC
                or self._spawn_center_stall_alerted):
            return False

        self._spawn_center_stall_alerted = True
        alert = {
            "stationary_sec": stationary_sec,
            "latitude": center[0],
            "longitude": center[1],
            "movement_threshold_km": SPAWN_CENTER_MOVEMENT_THRESHOLD_KM,
        }
        log_action("msfs.spawn_center_stalled",
                   stationary_sec=round(stationary_sec, 1),
                   threshold_sec=SPAWN_CENTER_STALL_SEC,
                   movement_threshold_m=round(
                       SPAWN_CENTER_MOVEMENT_THRESHOLD_KM * 1000.0, 1
                   ),
                   latitude=round(center[0], 6),
                   longitude=round(center[1], 6))
        callback = self.on_spawn_center_stalled
        if callable(callback):
            try:
                callback(alert)
            except Exception as exc:
                log_action("msfs.spawn_center_alert_callback_error", error=str(exc))
        return True

    def connect(self):
        """Blockierender Verbindungsversuch (im Worker-Thread aufrufen)."""
        self.sm = msfs_connect()
        return self.sm

    @property
    def available(self):
        return self.sm is not None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def ai_injection_enabled(self):
        return self._ai_injection_enabled.is_set()

    def set_ai_injection_enabled(self, enabled):
        enabled = bool(enabled)
        changed = self.ai_injection_enabled != enabled
        if enabled:
            self._ai_injection_enabled.set()
        else:
            self._ai_injection_enabled.clear()
        if changed:
            log_action("msfs.ai_injection_toggled", enabled=enabled)
        return changed

    def set_ignored_aircraft_hexes(self, hex_codes):
        """Replace the local + shared ICAO-hex exclusions used by the AI runner."""
        values = hex_codes if isinstance(hex_codes, (list, tuple, set, frozenset)) else ()
        normalized = {
            code for value in values
            if (code := _normalize_aircraft_hex(value))
        }
        with self._controls_lock:
            changed = normalized != self._ignored_aircraft_hexes
            self._ignored_aircraft_hexes = normalized
        if changed:
            log_action("msfs.ai_ignore_rules_updated", ignored_count=len(normalized))
        return changed

    def ignored_aircraft_hexes(self):
        with self._controls_lock:
            return frozenset(self._ignored_aircraft_hexes)

    def request_clear_and_restart(self, source="local"):
        """Remove current AI objects; the live runner will immediately repopulate."""
        self._clear_restart_requested.set()
        log_action("msfs.ai_clear_restart_requested", source=source,
                   runner_running=self.running)
        return True

    def _discard_dummy(self, call, dummy, reason):
        spawn_mgr = getattr(dummy, "spawn_mgr", None)
        if spawn_mgr is None:
            spawn_mgr = getattr(self.sm, "_spawn_manager", None)
        cancel = getattr(spawn_mgr, "cancel_queued_spawn", None)
        if callable(cancel):
            try:
                cancel(dummy, reason=reason)
            except Exception as exc:
                log_action("msfs.ai_spawn_cancel_failed", callsign=call,
                           reason=reason, error=str(exc))
        try:
            removed = bool(dummy.despawn())
        except Exception as exc:
            removed = False
            log_action("msfs.ai_despawn_error", callsign=call,
                       reason=reason, error=str(exc))
        log_action("msfs.ai_aircraft_cleared", callsign=call,
                   aircraft_hex=getattr(dummy, "hex_code", None),
                   reason=reason, removed=removed)
        return removed

    def _clear_dummy_aircraft(self, dummies, reason):
        for call, dummy in list(dummies.items()):
            self._discard_dummy(call, dummy, reason)
        dummies.clear()

    def _remove_ignored_dummy_aircraft(self, dummies, ignored_hexes):
        for call, dummy in list(dummies.items()):
            hex_code = _normalize_aircraft_hex(getattr(dummy, "hex_code", ""))
            if not hex_code or hex_code not in ignored_hexes:
                continue
            self._discard_dummy(call, dummy, "ignored_aircraft")
            dummies.pop(call, None)

    def _catalog_block_reason(self, catalog, catalog_has_titles):
        """Explain why spawning must wait for the selected Community catalog."""
        if catalog_has_titles:
            return None
        if not (self.require_aircraft_catalog or self.community_directory):
            return None
        if self.require_aircraft_catalog and not self.community_directory:
            return "awaiting_community_selection"
        return "catalog_loading" if catalog is None else "catalog_empty"

    def _report_player_position_unavailable(self, diagnostics, now=None):
        """Log detailed invalid coordinates at transitions and at a calm interval."""
        now = time.time() if now is None else float(now)
        diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
        raw_position = diagnostics.get("raw_position")
        if not isinstance(raw_position, dict):
            received = diagnostics.get("received_simvars")
            received = received if isinstance(received, dict) else {}
            raw_position = {
                "latitude": received.get("PLANE_LATITUDE"),
                "longitude": received.get("PLANE_LONGITUDE"),
                "altitude_ft": received.get("PLANE_ALTITUDE"),
                "heading_raw_rad": received.get("PLANE_HEADING_DEGREES_TRUE"),
            }
        coordinate_errors = diagnostics.get("coordinate_errors")
        coordinate_errors = coordinate_errors if isinstance(coordinate_errors, dict) else {}

        if self._position_unavailable_since is None:
            self._position_unavailable_since = now
            self._position_unavailable_diagnostics = dict(diagnostics)
            log_action(
                "msfs.player_position_lost",
                reason=diagnostics.get("reason", "unknown"),
                raw_position=raw_position,
                coordinate_errors=coordinate_errors,
                diagnostics=diagnostics,
            )

        wait_sec = max(0.0, now - self._position_unavailable_since)
        if now - self._last_position_warning >= 10.0:
            log_action(
                "msfs.player_position_unavailable",
                wait_sec=round(wait_sec, 1),
                reason=diagnostics.get("reason", "unknown"),
                raw_position=raw_position,
                coordinate_errors=coordinate_errors,
                diagnostics=diagnostics,
            )
            print(
                "[MSFS] Waiting for a valid player position from SimConnect "
                f"(wait={wait_sec:.1f}s; reason={diagnostics.get('reason', 'unknown')}; "
                f"lat={raw_position.get('latitude')!r} "
                f"[{coordinate_errors.get('PLANE_LATITUDE', 'ok')}], "
                f"lon={raw_position.get('longitude')!r} "
                f"[{coordinate_errors.get('PLANE_LONGITUDE', 'ok')}], "
                f"alt_ft={raw_position.get('altitude_ft')!r}, "
                f"heading_raw_rad={raw_position.get('heading_raw_rad')!r})"
            )
            self._last_position_warning = now

    def _report_player_position_available(self, lat, lon, alt=None, heading=None):
        unavailable_since = self._position_unavailable_since
        if unavailable_since is None and self._position_available_reported:
            return False

        diagnostics = getattr(
            self.sm, "_ltu_player_position_diagnostics", {}
        ) or {}
        alt_ft = _finite_simvar(alt)
        heading_deg = _finite_simvar(heading)
        position = {
            "latitude": round(float(lat), 6),
            "longitude": round(float(lon), 6),
            "altitude_ft": round(alt_ft, 1) if alt_ft is not None else None,
            "heading_deg": round(heading_deg, 1) if heading_deg is not None else None,
        }
        if unavailable_since is None:
            log_action(
                "msfs.player_position_available",
                position=position,
                diagnostics=diagnostics,
            )
            print("[MSFS] Valid player position received: "
                  f"lat={position['latitude']:.6f}, "
                  f"lon={position['longitude']:.6f}, "
                  f"alt_ft={position['altitude_ft']!r}, "
                  f"heading_deg={position['heading_deg']!r}")
        else:
            unavailable_sec = max(0.0, time.time() - unavailable_since)
            log_action(
                "msfs.player_position_recovered",
                unavailable_sec=round(unavailable_sec, 1),
                position=position,
                previous_diagnostics=self._position_unavailable_diagnostics,
                diagnostics=diagnostics,
            )
            print("[MSFS] Player position valid again after "
                  f"{unavailable_sec:.1f}s: lat={position['latitude']:.6f}, "
                  f"lon={position['longitude']:.6f}, "
                  f"alt_ft={position['altitude_ft']!r}, "
                  f"heading_deg={position['heading_deg']!r}")

        self._position_available_reported = True
        self._position_unavailable_since = None
        self._position_unavailable_diagnostics = None
        return True

    def start(self):
        log_action("msfs.ai_runner_start_requested", available=self.available,
                   already_running=self.running,
                   ai_injection_enabled=self.ai_injection_enabled,
                   require_aircraft_catalog=self.require_aircraft_catalog,
                   max_active_ai=MAX_ACTIVE_AI,
                   spawn_radius_km=round(float(MAX_SPAWN_DISTANCE_KM), 1),
                   traffic_query_radius_km=AI_TRAFFIC_QUERY_RADIUS_KM)
        if not self.available or self.running:
            return
        self._last_position_warning = 0.0
        self._position_unavailable_since = None
        self._position_unavailable_diagnostics = None
        self._position_available_reported = False
        self._reset_spawn_center_monitor()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,),
                                        daemon=True, name="MSFS-AI-traffic")
        self._thread.start()
        if self.ai_injection_enabled:
            print("[MSFS] AI-Traffic-Injection gestartet")
        else:
            print("[MSFS] Spielerpositions-Tracking gestartet; AI-Injektion pausiert")

    def stop(self):
        log_action("msfs.ai_runner_stop_requested", was_running=self.running)
        if self._stop is not None:
            self._stop.set()
        self._thread = None
        print("[MSFS] SimConnect-Worker gestoppt")

    def _run(self, stop_event):
        log_action("msfs.ai_runner_loop_started")
        print("MSFS erkannt → SimConnect-Spielerpositions-Worker")
        # Delay loading modelmap.txt until spawning is actually allowed. When
        # the Community prompt is deferred, no model should be selected from
        # that global rule map before the selected folder has been scanned.
        model_map = None
        catalog = None
        catalog_has_titles = False
        route_cache = RouteCache()
        taxiway_index = LocalTaxiwayIndex(community_directory=self.community_directory)
        dummies = {}
        unavailable_title_keys = set()
        catalog_warning_state = None
        parked_filler = None
        filler_checked = False
        last_parked_filler_limit = max(0, int(MAX_PARKED_FILLERS))
        last_injection_enabled = self.ai_injection_enabled

        while not stop_event.is_set():
            try:
                if self._clear_restart_requested.is_set():
                    self._clear_restart_requested.clear()
                    self._reset_spawn_center_monitor()
                    self._clear_dummy_aircraft(dummies, "clear_and_restart")
                    if parked_filler is not None:
                        try:
                            parked_filler.stop()
                        except Exception as exc:
                            log_action("msfs.parked_filler_cleanup_failed",
                                       error=str(exc))
                        parked_filler = None
                    filler_checked = False
                    log_action("msfs.ai_clear_restart_applied",
                               ai_injection_enabled=self.ai_injection_enabled)

                ignored_hexes = self.ignored_aircraft_hexes()
                self._remove_ignored_dummy_aircraft(dummies, ignored_hexes)
                current_parked_limit = max(0, int(MAX_PARKED_FILLERS))
                if current_parked_limit != last_parked_filler_limit:
                    if parked_filler is not None:
                        parked_filler.max_aircraft = current_parked_limit
                        if (current_parked_limit > last_parked_filler_limit
                                and parked_filler.spawned_count < current_parked_limit):
                            parked_filler.exhausted = False
                    elif current_parked_limit > 0:
                        filler_checked = False
                    last_parked_filler_limit = current_parked_limit
                injection_enabled = self.ai_injection_enabled
                if not injection_enabled:
                    self._reset_spawn_center_monitor()
                if injection_enabled != last_injection_enabled:
                    log_action("msfs.ai_injection_state_applied",
                               enabled=injection_enabled,
                               active_aircraft=len(dummies))
                    if not injection_enabled:
                        for call, dummy in list(dummies.items()):
                            self._discard_dummy(
                                call, dummy, "ai_injection_disabled"
                            )
                        dummies.clear()
                        if parked_filler is not None:
                            try:
                                parked_filler.stop()
                            except Exception as exc:
                                log_action("msfs.parked_filler_cleanup_failed",
                                           error=str(exc))
                            parked_filler = None
                        filler_checked = False
                    last_injection_enabled = injection_enabled

                selected_catalog = self.aircraft_catalog
                if selected_catalog is not catalog:
                    catalog = selected_catalog
                    catalog_has_titles = bool(catalog is not None and catalog.models)
                    catalog_warning_state = None
                    if catalog is not None:
                        log_action(
                            "msfs.aircraft_catalog_available",
                            community_directory=self.community_directory,
                            title_count=len(catalog.titles),
                        )
                catalog_block_reason = self._catalog_block_reason(
                    catalog, catalog_has_titles
                )
                catalog_blocked = catalog_block_reason is not None
                spawn_mgr = getattr(self.sm, "_spawn_manager", None)
                if spawn_mgr is not None:
                    spawn_mgr.gate_sync_reader = self.gate_sync_reader
                if (injection_enabled and spawn_mgr is not None and not filler_checked
                        and not catalog_blocked):
                    filler_checked = True
                    if MAX_PARKED_FILLERS > 0 and getattr(spawn_mgr, "_has_parked_api", False):
                        parked_title = PARKED_FILLER_MODEL
                        if catalog_has_titles and not PARKED_FILLER_MODEL_OVERRIDE:
                            parked_title = catalog.default_title(
                                preferred_title=DEFAULT_PARKED_FILLER_MODEL
                            ) or PARKED_FILLER_MODEL
                        parked_filler = ParkedFillerController(
                            spawn_mgr, aircraft_title=parked_title,
                            gate_sync_reader=self.gate_sync_reader,
                        )
                        log_action("msfs.parked_filler_model_selected", title=parked_title)
                        print(f"[Parking filler] Enabled (cap: {MAX_PARKED_FILLERS}, "
                              f"model: {parked_title or '(empty)'})")
                    elif MAX_PARKED_FILLERS > 0:
                        print("[Parking filler] Disabled: SimConnect parked-aircraft API unavailable")

                plat, plon, palt, phd = get_player_position(self.sm)
                if plat is None or plon is None:
                    self._reset_spawn_center_monitor()
                    if injection_enabled and spawn_mgr is not None:
                        spawn_mgr.tick()
                    diagnostics = getattr(
                        self.sm, "_ltu_player_position_diagnostics", {}
                    ) or {}
                    self._report_player_position_unavailable(diagnostics)
                    time.sleep(1)
                    continue
                self._report_player_position_available(plat, plon, palt, phd)
                self._last_position_warning = 0.0

                player_on_ground = (
                    get_player_on_ground(self.sm) if injection_enabled else False
                )
                if self.on_own_position is not None:
                    try:
                        self.on_own_position(plat, plon, palt, phd)
                    except Exception as e:
                        print(f"[MSFS] on_own_position Fehler: {e}")

                # SimConnect position polling is independent of AI spawning:
                # TCAS follow and the live map still need the player's position
                # while the user has paused simulator AI traffic.
                if not injection_enabled:
                    time.sleep(1)
                    continue

                self._monitor_spawn_center(plat, plon)
                if spawn_mgr is not None:
                    spawn_mgr.set_player_position(plat, plon, palt)
                    spawn_mgr.tick()

                traffic = fetch_adsb_traffic(
                    plat, plon, AI_TRAFFIC_QUERY_RADIUS_KM
                )
                log_action("msfs.traffic_poll_completed",
                           aircraft_received=len(traffic) if traffic is not None else 0)
                player_airport = (get_player_airport_icao(self.sm)
                                  or _infer_player_airport(plat, plon, traffic, route_cache))
                if spawn_mgr is not None and player_airport:
                    if spawn_mgr.player_airport_icao != player_airport:
                        print(f"[Airport] Player airport: {player_airport}")
                    spawn_mgr.player_airport_icao = player_airport
                if parked_filler is not None:
                    if player_airport:
                        parked_filler.set_airport(player_airport)
                    parked_filler.tick(player_on_ground, plat, plon)

                for ac in traffic:
                    info = parse_adsb(ac)
                    call = info["call"]
                    hex_code = _normalize_aircraft_hex(info.get("hex"))
                    if hex_code and hex_code in ignored_hexes:
                        continue
                    if not call or info["lat"] is None or info["lon"] is None:
                        continue
                    position_age = _finite_float(info.get("seen_pos"))
                    if position_age is not None and position_age > AI_PREDICTION_MAX_SEC:
                        continue
                    try:
                        info["lat"], info["lon"] = _validated_coordinates(
                            info["lat"], info["lon"]
                        )
                    except ValueError as exc:
                        log_action("msfs.aircraft_position_invalid",
                                   callsign=call, latitude=info.get("lat"),
                                   longitude=info.get("lon"), error=str(exc))
                        continue
                    # Use the actual ADS-B and player coordinates; provider
                    # ``dst`` is a query-relative nautical-mile value and may
                    # be stale or centered on another client/collector.
                    dist_km = _haversine_km(plat, plon, info["lat"], info["lon"])
                    if dist_km > MAX_SPAWN_DISTANCE_KM:
                        continue

                    if call not in dummies and catalog_blocked:
                        reason = catalog_block_reason
                        warning_key = (self.community_directory, reason)
                        if warning_key != catalog_warning_state:
                            log_action(
                                "msfs.aircraft_catalog_not_spawnable",
                                community_directory=self.community_directory or None,
                                reason=reason,
                            )
                            if reason == "awaiting_community_selection":
                                print("[Aircraft] AI spawns paused until a Community "
                                      "folder is selected and scanned")
                            else:
                                print("[Aircraft] Waiting for a non-empty aircraft.cfg catalog "
                                      f"from {self.community_directory!r}; modelmap.txt alone "
                                      "does not verify that a model is installed")
                            catalog_warning_state = warning_key
                        continue
                    if not catalog_blocked:
                        catalog_warning_state = None

                    route = route_cache.get(call)
                    relation = classify_airport_relation(info, route, plat, plon, player_airport)

                    if is_on_ground(info):
                        if relation == "arriving":
                            dummy = dummies.get(call)
                            if dummy is not None and is_explicitly_on_ground(info):
                                arrival_airport = (route or {}).get("dest_icao") or player_airport
                                dummy.begin_arrival_taxiway(arrival_airport, info)
                            continue
                        if relation != "departing" or not player_airport:
                            continue

                        reserved_gate = self.gate_sync_reader.nearby_gate(
                            info["lat"], info["lon"], airport_icao=player_airport,
                            radius_m=DEFAULT_GATE_MATCH_RADIUS_M,
                        )
                        if reserved_gate is not None:
                            log_action(
                                "msfs.ai_spawn_skipped_reserved_gate",
                                callsign=call, airport=player_airport,
                                gate=reserved_gate.get("id"),
                                gate_status=reserved_gate.get("status"),
                            )
                            existing = dummies.pop(call, None)
                            if existing is not None:
                                self._discard_dummy(
                                    call, existing, "reserved_gate_sync"
                                )
                            continue

                    if model_map is None:
                        model_map = get_model_resolver()
                    preferred_title = ""
                    if model_map.has_explicit_rule(info["type"], call):
                        preferred_title = model_map.resolve(info["type"], call)
                    if catalog_has_titles:
                        aircraft_title = catalog.resolve_title(
                            info["type"], callsign=call, preferred_title=preferred_title
                        )
                        if not aircraft_title:
                            unavailable_key = (call, info["type"])
                            if unavailable_key not in unavailable_title_keys:
                                unavailable_title_keys.add(unavailable_key)
                                log_action(
                                    "msfs.aircraft_title_unavailable",
                                    callsign=call,
                                    aircraft_type=info["type"],
                                )
                            continue
                        unavailable_title_keys.discard((call, info["type"]))
                    else:
                        if not model_map.is_spawnable(info["type"], call):
                            continue
                        aircraft_title = model_map.resolve(info["type"], call)
                    if call not in dummies and len(dummies) >= MAX_ACTIVE_AI:
                        continue
                    spawn_mode = "airborne"
                    airport_icao = ""
                    use_parked_api = None
                    if is_on_ground(info) and relation == "departing" and player_airport:
                        spawn_mode = DummyAircraft.STATE_PARKED
                        airport_icao = player_airport
                        use_parked_api = not self.gate_sync_reader.has_active_gates(
                            player_airport
                        )

                    if call not in dummies:
                        log_action(
                            "msfs.aircraft_title_selected",
                            callsign=call,
                            aircraft_type=info["type"],
                            title=aircraft_title,
                            source=("aircraft.cfg" if catalog_has_titles
                                    else "modelmap.txt"),
                        )
                        dummies[call] = DummyAircraft(
                            self.sm, aircraft_title, info, route=route,
                            spawn_mode=spawn_mode, airport_icao=airport_icao,
                            use_parked_api=use_parked_api,
                        )
                    else:
                        dummies[call].update_target(info, route=route)

                for call, dummy in list(dummies.items()):
                    if dummy.spawn_failure_reason:
                        log_action("msfs.ai_spawn_failed", callsign=call,
                                   reason=dummy.spawn_failure_reason)
                        dummies.pop(call, None)
                        continue
                    if dummy.state == DummyAircraft.STATE_ARRIVAL_TAXIWAY:
                        if dummy.process_arrival_taxiway(taxiway_index):
                            if self._discard_dummy(
                                    call, dummy, "arrival_taxiway_complete"):
                                del dummies[call]
                            else:
                                dummy.arrival_taxiway_remove_attempts += 1
                                if (dummy.arrival_taxiway_remove_attempts
                                        >= ARRIVAL_TAXIWAY_REMOVE_RETRIES):
                                    log_action(
                                        "msfs.arrival_despawn_retries_exhausted",
                                        callsign=call, object_id=dummy.ai_id,
                                        attempts=dummy.arrival_taxiway_remove_attempts,
                                    )
                                    del dummies[call]
                                else:
                                    dummy.arrival_taxiway_remove_at = (
                                        time.monotonic() + 1.0
                                    )
                        continue
                    if dummy.should_despawn():
                        self._discard_dummy(call, dummy, "stale_aircraft")
                        del dummies[call]
                    else:
                        dummy.interpolate_and_update()

                time.sleep(1)
            except Exception as e:
                first_failure = self._loop_error_tracker.record_failure(
                    "runner_loop", "msfs.ai_runner_error", e
                )
                if first_failure:
                    print("Fehler im MSFS‑Dummy‑Modus:", e)
                time.sleep(2)
            else:
                recovered = self._loop_error_tracker.record_recovery(
                    "runner_loop", "msfs.ai_runner_recovered"
                )
                if recovered:
                    print("[MSFS] AI-Traffic-Loop nach vorübergehendem Fehler wiederhergestellt")

        if parked_filler is not None:
            try:
                parked_filler.stop()
            except Exception as e:
                print(f"[Parking filler] Cleanup failed: {e}")
        for call, dummy in list(dummies.items()):
            self._discard_dummy(call, dummy, "runner_shutdown")
        dummies.clear()
        log_action("msfs.ai_runner_loop_stopped")
        print("[MSFS] AI traffic mode beendet")
