"""Best-effort taxiway lookup from the airport layouts in local MSFS scenery.

Only the airport and taxiway records of the BGL files are read, and that runs
on a daemon worker so the SimConnect loop never stalls. If the scenery can't be
read, the caller can still remove the landed aircraft at its touchdown point.
"""

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import struct
import threading


_BGL_MAGIC = 0x19920201
_AIRPORT_SECTIONS = {0x0003, 0x003C}
_AIRPORT_RECORDS = {0x003C, 0x0056, 0x0113}
_TAXI_POINT_RECORDS = {0x001A, 0x00AC}
_TAXI_PATH_RECORDS = {0x001C, 0x0040, 0x00AE, 0x00D4}
_TAXI_PATH_END_OFFSET_MSFS = 46
_MAX_BGL_SECTIONS = 100_000
_MAX_AIRPORT_RECORD_SIZE = 8 * 1024 * 1024
_MAX_SCENERY_FILES = 100_000
_MAX_TAXIWAY_SNAP_M = 1_500.0

# Airport subrecords observed in FS9/FSX/MSFS layouts. The list validates
# candidate airport-header sizes before interpreting their taxi network.
_KNOWN_AIRPORT_SUBRECORDS = frozenset({
    0x0019, 0x0066, 0x0004, 0x003E, 0x00CE, 0x0022, 0x0026, 0x0011,
    0x0012, 0x0033, 0x00DB, 0x0037, 0x00AF, 0x00D3, 0x00D0, 0x0030,
    0x0041, 0x00B0, 0x0031, 0x001A, 0x00AC, 0x003D, 0x00AD, 0x00E7,
    0x001B, 0x001C, 0x0040, 0x00AE, 0x00D4, 0x001D, 0x003A, 0x0024,
    0x00FA, 0x0038, 0x0039, 0x003B, 0x0042, 0x0048, 0x0057, 0x0058,
    0x0059, 0x005A, 0x005B, 0x00CD, 0x00CF, 0x00D8, 0x00D9, 0x00DD,
    0x00DE, 0x00E8, 0x00E9, 0x005C, 0x005D, 0x006A, 0x00FB, 0x00FF,
    0x0102,
})
_AIRPORT_HEADER_CANDIDATES = tuple(sorted(set(
    (0x44, 0x5C, 0x38, 0x40, 0x34)
    + tuple(0x44 + 4 * offset for offset in range(1, 9))
)))
_TAXI_PATH_MIN_SIZE = {0x001C: 20, 0x0040: 36, 0x00AE: 40, 0x00D4: 48}


@dataclass(frozen=True)
class AirportTaxiwayLayout:
    ident: str
    latitude: float
    longitude: float
    elevation_ft: float
    taxi_points: tuple
    taxi_edges: tuple


@dataclass(frozen=True)
class TaxiwayTarget:
    airport_icao: str
    latitude: float
    longitude: float
    heading_deg: float
    elevation_ft: float
    distance_m: float


def _decode_latitude(raw):
    return 90.0 - raw * (180.0 / 536870912.0)


def _decode_longitude(raw):
    return raw * (360.0 / 805306368.0) - 180.0


def _decode_base38(value, max_chars):
    result = []
    for _ in range(max_chars):
        digit = value % 38
        value //= 38
        if 2 <= digit <= 11:
            result.append(chr(ord("0") + digit - 2))
        elif digit >= 12:
            result.append(chr(ord("A") + digit - 12))
        else:
            break
    return "".join(reversed(result))


def _airport_ident(record):
    record_id = struct.unpack_from("<H", record, 0)[0]
    if record_id == 0x0113 and len(record) >= 0x54:
        value = struct.unpack_from("<Q", record, 0x4C)[0] >> 6
        return _decode_base38(value, 8)
    if len(record) >= 44:
        value = struct.unpack_from("<I", record, 40)[0] >> 5
        return _decode_base38(value, 5)
    return ""


def _coordinate_pair(blob, offset):
    lon_raw, lat_raw = struct.unpack_from("<II", blob, offset)
    lat, lon = _decode_latitude(lat_raw), _decode_longitude(lon_raw)
    if not (math.isfinite(lat) and math.isfinite(lon)
            and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError("airport BGL contains an invalid coordinate")
    return lat, lon


def _chain_score(record, start):
    if start > len(record):
        return None
    if start == len(record):
        return True, True, 0
    position = start
    count = 0
    known = True
    while position + 6 <= len(record):
        record_id, record_size = struct.unpack_from("<HI", record, position)
        if record_size < 6 or position + record_size > len(record):
            return None
        known = known and record_id in _KNOWN_AIRPORT_SUBRECORDS
        position += record_size
        count += 1
    if count == 0:
        return None
    return known, position == len(record), count


def _find_airport_subrecord_start(record):
    candidates = []
    for start in _AIRPORT_HEADER_CANDIDATES:
        score = _chain_score(record, start)
        if score is not None:
            candidates.append((score, start))
    return max(candidates)[1] if candidates else None


def _array_element_size(record, count, minimum):
    available = len(record) - 8
    if count and available % count == 0 and available // count >= minimum:
        return available // count
    return minimum


def _parse_taxi_points(record):
    count = struct.unpack_from("<H", record, 6)[0]
    minimum = 16 if struct.unpack_from("<H", record, 0)[0] == 0x00AC else 12
    element_size = _array_element_size(record, count, minimum)
    points = []
    for index in range(count):
        offset = 8 + index * element_size
        if offset + 12 > len(record):
            break
        try:
            points.append(_coordinate_pair(record, offset + 4))
        except (ValueError, struct.error):
            continue
    return points


def _parse_taxi_paths(record):
    record_id = struct.unpack_from("<H", record, 0)[0]
    count = struct.unpack_from("<H", record, 6)[0]
    element_size = _array_element_size(
        record, count, _TAXI_PATH_MIN_SIZE.get(record_id, 20)
    )
    paths = []
    for index in range(count):
        offset = 8 + index * element_size
        if offset + 20 > len(record):
            break
        start = struct.unpack_from("<H", record, offset)[0]
        flags = struct.unpack_from("<H", record, offset + 2)[0]
        kind = record[offset + 4] & 0x0F
        end = flags & 0x0FFF
        if (record_id == 0x00D4
                and offset + _TAXI_PATH_END_OFFSET_MSFS + 2 <= len(record)):
            end = struct.unpack_from("<H", record,
                                     offset + _TAXI_PATH_END_OFFSET_MSFS)[0]
        # MSFS airport path types 1 and 4 are taxiway/connector edges;
        # type 2 is a runway, which must never be selected as a taxiway.
        if kind in (1, 4) and start != end:
            paths.append((start, end))
    return paths


def decode_airport_taxiway_layout(record, requested_icao):
    """Decode taxi nodes/edges from one airport BGL record, or return None."""
    if len(record) < 24:
        return None
    record_id, record_size = struct.unpack_from("<HI", record, 0)
    if record_id not in _AIRPORT_RECORDS or record_size > len(record):
        return None
    record = record[:record_size]
    ident = _airport_ident(record).upper().strip()
    if ident != str(requested_icao or "").upper().strip():
        return None
    try:
        latitude, longitude = _coordinate_pair(record, 12)
        elevation_m = struct.unpack_from("<i", record, 20)[0] / 1000.0
    except (ValueError, struct.error):
        return None

    start = _find_airport_subrecord_start(record)
    if start is None:
        return None
    taxi_points = []
    raw_paths = []
    position = start
    while position + 6 <= len(record):
        subrecord_id, subrecord_size = struct.unpack_from("<HI", record, position)
        if subrecord_size < 6 or position + subrecord_size > len(record):
            break
        subrecord = record[position:position + subrecord_size]
        try:
            if subrecord_id in _TAXI_POINT_RECORDS and len(subrecord) >= 8:
                taxi_points.extend(_parse_taxi_points(subrecord))
            elif subrecord_id in _TAXI_PATH_RECORDS and len(subrecord) >= 8:
                raw_paths.extend(_parse_taxi_paths(subrecord))
        except (IndexError, struct.error):
            pass
        position += subrecord_size

    edges = tuple((a, b) for a, b in raw_paths
                  if 0 <= a < len(taxi_points) and 0 <= b < len(taxi_points))
    if not taxi_points or not edges:
        return None
    return AirportTaxiwayLayout(
        ident=ident,
        latitude=latitude,
        longitude=longitude,
        elevation_ft=elevation_m * 3.28084,
        taxi_points=tuple(taxi_points),
        taxi_edges=edges,
    )


def _airport_layouts_in_bgl(path, requested_icao):
    """Read airport records only; never load the entire BGL into memory."""
    layouts = []
    try:
        file_size = os.path.getsize(path)
        if file_size < 24:
            return layouts
        with open(path, "rb") as stream:
            header = stream.read(24)
            if len(header) != 24:
                return layouts
            magic, header_size, _low, _high, _magic2, section_count = struct.unpack(
                "<6I", header
            )
            if (magic != _BGL_MAGIC or header_size < 24
                    or header_size > file_size
                    or section_count > _MAX_BGL_SECTIONS
                    or header_size + section_count * 20 > file_size):
                return layouts

            for section_index in range(section_count):
                stream.seek(header_size + section_index * 20)
                section_header = stream.read(20)
                if len(section_header) != 20:
                    break
                section_type, size_value, subsection_count, subsection_offset, _total = (
                    struct.unpack("<5I", section_header)
                )
                if section_type not in _AIRPORT_SECTIONS:
                    continue
                subsection_size = ((size_value & 0x10000) | 0x40000) >> 14
                if subsection_size not in (16, 20):
                    continue
                if (subsection_count > _MAX_BGL_SECTIONS
                        or subsection_offset + subsection_count * subsection_size > file_size):
                    continue

                for subsection_index in range(subsection_count):
                    stream.seek(subsection_offset + subsection_index * subsection_size)
                    subsection = stream.read(subsection_size)
                    if len(subsection) != subsection_size:
                        break
                    if subsection_size == 16:
                        _qmid, _unused, data_offset, data_size = struct.unpack(
                            "<4I", subsection
                        )
                    else:
                        _qmid_a, _qmid_b, _unused, data_offset, data_size = struct.unpack(
                            "<5I", subsection
                        )
                    data_end = data_offset + data_size
                    if (data_size < 6 or data_offset < 24 or data_end > file_size):
                        continue
                    position = data_offset
                    while position + 6 <= data_end:
                        stream.seek(position)
                        record_header = stream.read(6)
                        if len(record_header) != 6:
                            break
                        record_id, record_size = struct.unpack("<HI", record_header)
                        if record_size < 6 or position + record_size > data_end:
                            break
                        if (record_id in _AIRPORT_RECORDS
                                and record_size <= _MAX_AIRPORT_RECORD_SIZE):
                            stream.seek(position)
                            record = stream.read(record_size)
                            layout = decode_airport_taxiway_layout(record, requested_icao)
                            if layout is not None:
                                layouts.append(layout)
                        position += record_size
    except (OSError, OverflowError, struct.error, ValueError):
        return layouts
    return layouts


def _normal_path(value):
    if not value:
        return None
    try:
        return Path(os.path.expandvars(os.path.expanduser(
            str(value).strip().strip('"').strip("'")
        )))
    except (TypeError, ValueError, OSError):
        return None


def _read_installed_packages_path(usercfg):
    try:
        content = Path(usercfg).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        match = re.match(r"^\s*InstalledPackagesPath\s+(.+?)\s*$", line, re.IGNORECASE)
        if match:
            return _normal_path(match.group(1).strip().strip('"').strip("'"))
    return None


def discover_msfs_scenery_roots(community_directory=None, environ=None,
                                appdata=None, local_app_data=None):
    """Return prioritized groups of local scenery roots (override/community/official)."""
    env = os.environ if environ is None else environ
    appdata_root = Path(appdata or env.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    local_root = Path(local_app_data or env.get("LOCALAPPDATA")
                      or (Path.home() / "AppData" / "Local"))
    explicit, community, official, fallback = [], [], [], []

    def add_unique(group, path):
        path = _normal_path(path)
        if path is None or not path.exists():
            return
        key = os.path.normcase(os.path.abspath(str(path)))
        if all(os.path.normcase(os.path.abspath(str(existing))) != key
               for existing in group):
            group.append(path)

    def add_package_root(path):
        path = _normal_path(path)
        if path is None or not path.exists():
            return
        name = path.name.casefold()
        if name == "community":
            add_unique(community, path)
            add_unique(official, path.parent / "Official")
        elif name == "official":
            add_unique(official, path)
        elif (path / "Community").is_dir() or (path / "Official").is_dir():
            add_unique(community, path / "Community")
            add_unique(official, path / "Official")
        else:
            add_unique(fallback, path)

    scenery_override = _normal_path(env.get("MSFS_SCENERY_PATH"))
    if scenery_override is not None:
        add_unique(explicit, scenery_override)
    add_package_root(env.get("MSFS_PACKAGES_PATH"))
    add_package_root(community_directory or env.get("MSFS_COMMUNITY_PATH"))

    usercfg_paths = [
        appdata_root / "Microsoft Flight Simulator" / "UserCfg.opt",
        appdata_root / "Microsoft Flight Simulator 2020" / "UserCfg.opt",
        appdata_root / "Microsoft Flight Simulator 2024" / "UserCfg.opt",
    ]
    try:
        usercfg_paths.extend(appdata_root.glob("*Flight Simulator*/UserCfg.opt"))
    except OSError:
        pass
    for usercfg in sorted(set(usercfg_paths), key=lambda item: str(item).casefold()):
        package_root = _read_installed_packages_path(usercfg)
        if package_root is not None:
            add_package_root(package_root)

    local_packages = local_root / "Packages"
    try:
        for package_app in local_packages.iterdir():
            if not package_app.is_dir():
                continue
            name = package_app.name.casefold()
            if ("flightsimulator" not in name and "flight.simulator" not in name
                    and "limitless" not in name):
                continue
            add_package_root(package_app / "LocalCache" / "Packages")
    except OSError:
        pass

    return tuple(tuple(group) for group in (explicit, community, official, fallback))


def _iter_bgl_files(root):
    root = Path(root)
    if root.is_file():
        if root.suffix.casefold() == ".bgl":
            yield root
        return
    if not root.is_dir():
        return
    count = 0
    for current, directories, filenames in os.walk(root):
        directories[:] = sorted((name for name in directories
                                 if not name.startswith(".")), key=str.casefold)
        for filename in sorted(filenames, key=str.casefold):
            if filename.casefold().endswith(".bgl"):
                yield Path(current) / filename
                count += 1
                if count >= _MAX_SCENERY_FILES:
                    return


class LocalTaxiwayIndex:
    """Asynchronously find the nearest taxiway segment in installed MSFS BGLs."""

    def __init__(self, community_directory=None, roots=None):
        self.roots = (tuple(tuple(group) for group in roots) if roots is not None
                      else discover_msfs_scenery_roots(community_directory))
        self._lock = threading.Lock()
        self._layouts = {}
        self._loading = set()
        self._loaded = set()
        self._errors = {}

    def find_nearest(self, airport_icao, latitude, longitude, heading_deg=None,
                     max_distance_m=_MAX_TAXIWAY_SNAP_M):
        ident = str(airport_icao or "").strip().upper()
        if len(ident) < 3 or len(ident) > 5:
            return None
        with self._lock:
            if ident not in self._loaded:
                if ident not in self._loading:
                    self._loading.add(ident)
                    worker = threading.Thread(
                        target=self._load_airport, args=(ident,),
                        daemon=True, name=f"MSFS-taxiway-{ident}",
                    )
                    worker.start()
                return None
            layouts = self._layouts.get(ident, ())

        targets = [nearest_taxiway(layout, latitude, longitude, heading_deg,
                                   max_distance_m)
                   for layout in layouts]
        targets = [target for target in targets if target is not None]
        return min(targets, key=lambda target: target.distance_m) if targets else None

    def _load_airport(self, ident):
        try:
            layouts = []
            seen_files = set()
            for group in self.roots:
                group_layouts = []
                for root in group:
                    for path in _iter_bgl_files(root):
                        try:
                            key = os.path.normcase(os.path.abspath(str(path)))
                        except OSError:
                            key = str(path)
                        if key in seen_files:
                            continue
                        seen_files.add(key)
                        group_layouts.extend(_airport_layouts_in_bgl(path, ident))
                if group_layouts:
                    layouts = group_layouts
                    break
            with self._lock:
                self._layouts[ident] = tuple(layouts)
                self._loaded.add(ident)
        except Exception as exc:
            with self._lock:
                self._layouts[ident] = ()
                self._errors[ident] = str(exc)
                self._loaded.add(ident)
        finally:
            with self._lock:
                self._loading.discard(ident)

    def status(self, airport_icao):
        ident = str(airport_icao or "").strip().upper()
        with self._lock:
            if ident in self._loading:
                return "loading"
            if ident in self._loaded:
                return "loaded" if self._layouts.get(ident) else "not_found"
        return "not_requested"

    def error(self, airport_icao):
        ident = str(airport_icao or "").strip().upper()
        with self._lock:
            return self._errors.get(ident)


def nearest_taxiway(layout, latitude, longitude, heading_deg=None,
                    max_distance_m=_MAX_TAXIWAY_SNAP_M):
    """Project a landing point onto the nearest taxiway edge (never a runway)."""
    try:
        latitude, longitude = float(latitude), float(longitude)
        max_distance_m = float(max_distance_m)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) for value in (latitude, longitude, max_distance_m)):
        return None
    if max_distance_m < 0:
        return None
    m_per_lat = 111_132.92
    m_per_lon = max(1.0, 111_412.84 * math.cos(math.radians(latitude)))
    best = None
    for start, end in layout.taxi_edges:
        if not (0 <= start < len(layout.taxi_points)
                and 0 <= end < len(layout.taxi_points)):
            continue
        a_lat, a_lon = layout.taxi_points[start]
        b_lat, b_lon = layout.taxi_points[end]
        ax, ay = (a_lon - longitude) * m_per_lon, (a_lat - latitude) * m_per_lat
        bx, by = (b_lon - longitude) * m_per_lon, (b_lat - latitude) * m_per_lat
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        if length_sq <= 1e-6:
            continue
        fraction = max(0.0, min(1.0, -(ax * dx + ay * dy) / length_sq))
        x, y = ax + fraction * dx, ay + fraction * dy
        distance = math.hypot(x, y)
        if distance > max_distance_m or (best is not None and distance >= best.distance_m):
            continue
        target_lat = latitude + y / m_per_lat
        target_lon = longitude + x / m_per_lon
        forward = math.degrees(math.atan2(dx, dy)) % 360.0
        reverse = (forward + 180.0) % 360.0
        current_heading = (float(heading_deg) % 360.0
                           if heading_deg is not None else forward)
        forward_delta = abs((forward - current_heading + 180.0) % 360.0 - 180.0)
        reverse_delta = abs((reverse - current_heading + 180.0) % 360.0 - 180.0)
        heading = forward if forward_delta <= reverse_delta else reverse
        best = TaxiwayTarget(
            airport_icao=layout.ident,
            latitude=target_lat,
            longitude=target_lon,
            heading_deg=heading,
            elevation_ft=layout.elevation_ft,
            distance_m=distance,
        )
    return best
