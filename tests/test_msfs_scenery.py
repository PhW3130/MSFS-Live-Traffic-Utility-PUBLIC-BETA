"""Regression tests for extracting airport taxiways from local MSFS BGL files."""

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import msfs_scenery


BGL_MAGIC = 0x19920201


def _encode_coordinate_pair(latitude, longitude):
    lon_raw = round((longitude + 180.0) * 805306368.0 / 360.0)
    lat_raw = round((90.0 - latitude) * 536870912.0 / 180.0)
    return struct.pack("<II", lon_raw, lat_raw)


def _encode_ident(ident):
    digits = {str(value): value + 2 for value in range(10)}
    letters = {chr(ord("A") + value): value + 12 for value in range(26)}
    value = 0
    for char in ident:
        value = value * 38 + (digits | letters)[char]
    return value << 5


def _encode_ident64(ident):
    digits = {str(value): value + 2 for value in range(10)}
    letters = {chr(ord("A") + value): value + 12 for value in range(26)}
    value = 0
    for char in ident:
        value = value * 38 + (digits | letters)[char]
    return value << 6


def _taxi_point_record_2024(points):
    record = bytearray(8 + 16 * len(points))
    struct.pack_into("<HIH", record, 0, 0x00AC, len(record), len(points))
    for index, (latitude, longitude) in enumerate(points):
        offset = 8 + index * 16
        record[offset] = 0
        record[offset + 4:offset + 12] = _encode_coordinate_pair(latitude, longitude)
    return record


def _taxi_path_record_2024(paths):
    record = bytearray(8 + 48 * len(paths))
    struct.pack_into("<HIH", record, 0, 0x00D4, len(record), len(paths))
    for index, (start, end, kind) in enumerate(paths):
        offset = 8 + index * 48
        struct.pack_into("<HHB", record, offset, start, 0, kind)
        struct.pack_into("<H", record, offset + 46, end)
    return record


def _airport_record_2024(ident="EDDF", latitude=50.0, longitude=8.0,
                         elevation_ft=364.0):
    record = bytearray(0x5C)
    record[12:20] = _encode_coordinate_pair(latitude, longitude)
    struct.pack_into("<i", record, 20, round(elevation_ft / 3.28084 * 1000.0))
    struct.pack_into("<Q", record, 0x4C, _encode_ident64(ident))
    record.extend(_taxi_point_record_2024([(50.0, 8.0), (50.001, 8.0)]))
    record.extend(_taxi_path_record_2024([(0, 1, 1)]))
    struct.pack_into("<HI", record, 0, 0x0113, len(record))
    return bytes(record)


def _taxi_point_record(points):
    record = bytearray(8 + 12 * len(points))
    struct.pack_into("<HIH", record, 0, 0x001A, len(record), len(points))
    for index, (latitude, longitude) in enumerate(points):
        offset = 8 + index * 12
        record[offset] = 0  # taxiway node
        record[offset + 1] = 0
        record[offset + 4:offset + 12] = _encode_coordinate_pair(latitude, longitude)
    return record


def _taxi_path_record(paths):
    record = bytearray(8 + 20 * len(paths))
    struct.pack_into("<HIH", record, 0, 0x001C, len(record), len(paths))
    for index, (start, end, kind) in enumerate(paths):
        offset = 8 + index * 20
        struct.pack_into("<HHB", record, offset, start, end, kind)
    return record


def _airport_record(ident="EDDF", latitude=50.0, longitude=8.0,
                    elevation_ft=364.0):
    taxi_points = [
        (50.0000, 8.0000),
        (50.0010, 8.0000),
        (50.0000, 8.0020),
        (50.0010, 8.0020),
    ]
    subrecords = [
        _taxi_point_record(taxi_points),
        _taxi_path_record([(0, 1, 1), (2, 3, 2)]),  # taxiway + runway
    ]
    record = bytearray(0x44)
    record[12:20] = _encode_coordinate_pair(latitude, longitude)
    struct.pack_into("<i", record, 20, round(elevation_ft / 3.28084 * 1000.0))
    struct.pack_into("<I", record, 40, _encode_ident(ident))
    record.extend(b"".join(subrecords))
    struct.pack_into("<HI", record, 0, 0x003C, len(record))
    return bytes(record)


def _bgl_file(airport_record):
    data_offset = 60
    header = struct.pack("<6I", BGL_MAGIC, 24, 0, 0, 0, 1)
    section = struct.pack("<5I", 0x0003, 0, 1, 44, len(airport_record) + 16)
    subsection = struct.pack("<4I", 0, 0, data_offset, len(airport_record))
    return header + section + subsection + airport_record


class MsfsSceneryTests(unittest.TestCase):
    def test_decodes_airport_taxiway_nodes_and_excludes_runway_edges(self):
        layout = msfs_scenery.decode_airport_taxiway_layout(
            _airport_record(), "EDDF"
        )

        self.assertIsNotNone(layout)
        self.assertEqual(layout.ident, "EDDF")
        self.assertAlmostEqual(layout.elevation_ft, 364.0, delta=0.01)
        self.assertEqual(len(layout.taxi_points), 4)
        self.assertEqual(layout.taxi_edges, ((0, 1),))

    def test_decodes_msfs_2024_header_and_expanded_taxi_records(self):
        layout = msfs_scenery.decode_airport_taxiway_layout(
            _airport_record_2024(), "EDDF"
        )

        self.assertIsNotNone(layout)
        self.assertEqual(layout.ident, "EDDF")
        self.assertEqual(layout.taxi_edges, ((0, 1),))

    def test_does_not_decode_a_different_airport_or_malformed_record(self):
        self.assertIsNone(msfs_scenery.decode_airport_taxiway_layout(
            _airport_record(), "EGLL"
        ))
        malformed = bytearray(_airport_record())
        struct.pack_into("<I", malformed, 2, len(malformed) + 20)
        self.assertIsNone(msfs_scenery.decode_airport_taxiway_layout(
            malformed, "EDDF"
        ))

    def test_reads_matching_airport_record_from_bgl_section(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "airport.bgl"
            path.write_bytes(_bgl_file(_airport_record()))

            layouts = msfs_scenery._airport_layouts_in_bgl(path, "EDDF")

        self.assertEqual(len(layouts), 1)
        self.assertEqual(layouts[0].ident, "EDDF")
        self.assertEqual(layouts[0].taxi_edges, ((0, 1),))

    def test_nearest_taxiway_projection_respects_distance_and_heading(self):
        layout = msfs_scenery.decode_airport_taxiway_layout(
            _airport_record(), "EDDF"
        )
        target = msfs_scenery.nearest_taxiway(
            layout, 50.0005, 8.0001, heading_deg=5.0, max_distance_m=200.0
        )

        self.assertIsNotNone(target)
        self.assertAlmostEqual(target.latitude, 50.0005, delta=1e-5)
        self.assertAlmostEqual(target.longitude, 8.0, delta=1e-5)
        self.assertLess(target.distance_m, 10.0)
        self.assertAlmostEqual(target.heading_deg, 0.0, delta=0.01)
        self.assertIsNone(msfs_scenery.nearest_taxiway(
            layout, 50.0005, 8.1, heading_deg=0.0, max_distance_m=200.0
        ))

    def test_local_index_loads_only_matching_airport_from_scanned_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "airport.BGL"
            path.write_bytes(_bgl_file(_airport_record()))
            index = msfs_scenery.LocalTaxiwayIndex(roots=((Path(directory),),))

            # Call the worker synchronously here; production launches it lazily
            # on a daemon thread so scenery I/O never blocks SimConnect polling.
            index._load_airport("EDDF")
            target = index.find_nearest("EDDF", 50.0005, 8.0001, 0.0)

        self.assertEqual(index.status("EDDF"), "loaded")
        self.assertIsNotNone(target)
        self.assertEqual(target.airport_icao, "EDDF")

    def test_discovery_reads_installed_packages_path_from_usercfg(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            packages = base / "Packages"
            (packages / "Community").mkdir(parents=True)
            (packages / "Official").mkdir()
            roaming = base / "Roaming" / "Microsoft Flight Simulator"
            roaming.mkdir(parents=True)
            (roaming / "UserCfg.opt").write_text(
                f'InstalledPackagesPath "{packages}"\n', encoding="utf-8"
            )

            roots = msfs_scenery.discover_msfs_scenery_roots(
                environ={}, appdata=base / "Roaming", local_app_data=base / "Local"
            )

        self.assertIn(packages / "Community", roots[1])
        self.assertIn(packages / "Official", roots[2])


if __name__ == "__main__":
    unittest.main()
