"""Tests for the read-only FlightMesh GateSync adapter."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from gate_sync import GateSyncReader, default_gate_sync_path


class GateSyncReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.path = Path(self.temp_dir.name) / "FlightMesh" / "GateSync" / "gates.json"
        self.clock = [datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)]

    def make_reader(self):
        return GateSyncReader(self.path, clock=lambda: self.clock[0])

    def write_payload(self, payload):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_default_path_uses_local_app_data_or_explicit_override(self):
        local_app_data = Path(r"C:\Users\pilot\AppData\Local")
        with patch.dict("os.environ", {"LOCALAPPDATA": str(local_app_data)}, clear=True):
            self.assertEqual(
                default_gate_sync_path(),
                local_app_data / "FlightMesh" / "GateSync" / "gates.json",
            )

        override = Path(self.temp_dir.name) / "custom-gates.json"
        with patch.dict("os.environ", {"FLIGHTMESH_GATESYNC_PATH": str(override)}, clear=True):
            self.assertEqual(default_gate_sync_path(), override)

    def test_missing_file_is_not_created(self):
        reader = self.make_reader()

        self.assertEqual(reader.snapshot(), [])
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())

    def test_snapshot_contains_only_valid_active_reserved_or_occupied_gates(self):
        self.write_payload({
            "schema_version": 1,
            "hub_id": "demo-hub",
            "revision": 7,
            "airports": [
                {
                    "icao": " eddf ",
                    "gates": [
                        {
                            "id": "A12", "name": "Gate A12", "lat": 50.033,
                            "lon": 8.570, "height_ft": 364,
                            "status": "reserved",
                            "expires_at": "2026-10-11T13:00:00Z",
                            "user": "not-exposed",
                        },
                        {
                            "id": "B3", "lat": 50.034, "lon": 8.571,
                            "status": "OCCUPIED",
                            "expires_at": "2026-10-11T13:00:00+00:00",
                        },
                        {"id": "C4", "lat": 50.035, "lon": 8.572, "status": "free"},
                        {
                            "id": "D5", "lat": 50.036, "lon": 8.573,
                            "status": "occupied",
                            "expires_at": "2026-10-11T11:59:59Z",
                        },
                        {"id": "E6", "lat": 500, "lon": 8.574, "status": "reserved"},
                    ],
                },
                {"icao": "KJFK", "gates": [
                    {"id": "A1", "lat": 40.64, "lon": -73.78, "status": "reserved"},
                ]},
            ],
        })
        before = self.path.read_bytes()
        before_mtime = self.path.stat().st_mtime_ns
        reader = self.make_reader()

        gates = reader.snapshot()

        self.assertEqual([gate["id"] for gate in gates], ["A12", "B3", "A1"])
        self.assertEqual(gates[0]["icao"], "EDDF")
        self.assertEqual(gates[0]["key"], "EDDF:A12")
        self.assertNotIn("user", gates[0])
        self.assertEqual(reader.gates_for_airport("eddf"), gates[:2])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.path.stat().st_mtime_ns, before_mtime)

    def test_cached_gates_disappear_when_their_expiry_time_passes(self):
        self.write_payload({
            "airports": [{"icao": "EDDF", "gates": [{
                "id": "A1", "lat": 50.0, "lon": 8.0,
                "status": "reserved", "expires_at": "2026-10-11T12:01:00Z",
            }]}],
        })
        reader = self.make_reader()

        self.assertEqual(len(reader.snapshot()), 1)
        self.clock[0] = datetime(2026, 10, 11, 12, 1, tzinfo=timezone.utc)
        self.assertEqual(reader.snapshot(), [])

    def test_nearby_gate_uses_airport_and_distance(self):
        self.write_payload({
            "airports": [{"icao": "EDDF", "gates": [{
                "id": "A1", "lat": 50.0, "lon": 8.0, "status": "occupied",
            }]}, {"icao": "KJFK", "gates": [{
                "id": "A2", "lat": 40.0, "lon": -73.0, "status": "reserved",
            }]}],
        })
        reader = self.make_reader()

        self.assertEqual(
            reader.nearby_gate(50.0001, 8.0, airport_icao="EDDF")["id"], "A1"
        )
        self.assertIsNone(reader.nearby_gate(50.01, 8.0, airport_icao="EDDF"))
        self.assertIsNone(reader.nearby_gate(50.0001, 8.0, airport_icao="KJFK"))

    def test_invalid_json_keeps_the_last_valid_snapshot(self):
        self.write_payload({
            "airports": [{"icao": "EDDF", "gates": [{
                "id": "A1", "lat": 50.0, "lon": 8.0, "status": "reserved",
            }]}],
        })
        reader = self.make_reader()
        valid_snapshot = reader.snapshot()
        self.path.write_text("{not valid json", encoding="utf-8")

        self.assertEqual(reader.snapshot(), valid_snapshot)
        self.assertTrue(reader.last_error)

        self.write_payload({"airports": []})
        self.assertEqual(reader.snapshot(), [])
        self.assertIsNone(reader.last_error)


if __name__ == "__main__":
    unittest.main()
