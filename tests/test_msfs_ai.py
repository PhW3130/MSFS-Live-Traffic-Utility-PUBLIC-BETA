"""Pure-Python regression tests for MSFS SimConnect AI traffic handling."""

import ctypes
import math
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import msfs_ai


class FakeSpawnManager:
    _has_parked_api = True

    def __init__(self, ground_altitudes=None):
        self.jobs = []
        self.removed = []
        self.positions = []
        self.ground_altitude_queries = []
        self.ground_altitudes = list(ground_altitudes or [])
        self.default_ground_altitude_ft = 364.0

    def queue_spawn(self, **kwargs):
        self.jobs.append(kwargs)

    def set_aircraft_position(self, object_id, lat, lon, alt, heading,
                              ground_speed=0, pitch=0, bank=0, on_ground=False):
        self.positions.append({
            "object_id": object_id, "lat": lat, "lon": lon, "alt": alt,
            "heading": heading, "ground_speed": ground_speed,
            "pitch": pitch, "bank": bank, "on_ground": on_ground,
        })
        return True

    def query_ground_altitude_ft(self, object_id, latitude, longitude,
                                 timeout=msfs_ai.ARRIVAL_GROUND_QUERY_TIMEOUT_SEC):
        self.ground_altitude_queries.append({
            "object_id": object_id, "latitude": latitude,
            "longitude": longitude, "timeout": timeout,
        })
        if self.ground_altitudes:
            return self.ground_altitudes.pop(0)
        return self.default_ground_altitude_ft

    def remove_aircraft(self, object_id):
        self.removed.append(object_id)
        return True


class FakeAircraftRequests:
    instances = []

    def __init__(self, sm, _time=10, _attemps=10):
        self.sm = sm
        self.options = (_time, _attemps)
        self.values = {
            "PLANE_LATITUDE": 52.5,
            "PLANE_LONGITUDE": 13.4,
            "PLANE_ALTITUDE": 1200.0,
            "PLANE_HEADING_DEGREES_TRUE": math.pi / 2,
        }
        self.instances.append(self)

    def get(self, name):
        return self.values.get(name)


class FakeCFunction:
    def __init__(self):
        self.argtypes = None
        self.restype = None
        self.last_args = None

    def __call__(self, *args):
        self.last_args = args
        return 0


class MsfsAiTests(unittest.TestCase):
    def test_default_spawn_radius_stays_inside_reliable_query_range(self):
        self.assertEqual(msfs_ai.DEFAULT_SPAWN_RADIUS_KM, 35.0)
        self.assertEqual(msfs_ai.AI_TRAFFIC_QUERY_RADIUS_KM, 80)
        self.assertLess(msfs_ai.DEFAULT_SPAWN_RADIUS_KM,
                        msfs_ai.AI_TRAFFIC_QUERY_RADIUS_KM)

    def test_spawn_center_stall_warns_once_and_rearms_after_movement(self):
        runner = msfs_ai.MsfsAiRunner()
        alerts = []
        runner.on_spawn_center_stalled = alerts.append
        start = 100.0

        self.assertFalse(runner._monitor_spawn_center(50.0, 8.0, now=start))
        # Small coordinate jitter is below the 100 m movement threshold.
        self.assertFalse(runner._monitor_spawn_center(
            50.0001, 8.00005, now=start + 300.0
        ))
        self.assertFalse(runner._monitor_spawn_center(
            50.0, 8.0, now=start + msfs_ai.SPAWN_CENTER_STALL_SEC - 0.1
        ))
        self.assertTrue(runner._monitor_spawn_center(
            50.0, 8.0, now=start + msfs_ai.SPAWN_CENTER_STALL_SEC
        ))
        self.assertEqual(len(alerts), 1)
        self.assertGreaterEqual(
            alerts[0]["stationary_sec"], msfs_ai.SPAWN_CENTER_STALL_SEC
        )
        self.assertFalse(runner._monitor_spawn_center(
            50.0, 8.0, now=start + 2 * msfs_ai.SPAWN_CENTER_STALL_SEC
        ))
        self.assertEqual(len(alerts), 1, "one alert per stationary episode")

        moved_at = start + 2 * msfs_ai.SPAWN_CENTER_STALL_SEC + 1.0
        self.assertFalse(runner._monitor_spawn_center(50.002, 8.0, now=moved_at))
        self.assertFalse(runner._monitor_spawn_center(
            50.002, 8.0,
            now=moved_at + msfs_ai.SPAWN_CENTER_STALL_SEC - 0.1,
        ))
        self.assertTrue(runner._monitor_spawn_center(
            50.002, 8.0,
            now=moved_at + msfs_ai.SPAWN_CENTER_STALL_SEC,
        ))
        self.assertEqual(len(alerts), 2, "movement rearms the warning")

    def test_runner_start_logs_active_ai_and_radius_limits(self):
        runner = msfs_ai.MsfsAiRunner()
        with patch.object(msfs_ai, "log_action") as log_action:
            runner.start()  # No SimConnect handle: must log, but not start a thread.

        self.assertEqual(log_action.call_args.args[0], "msfs.ai_runner_start_requested")
        self.assertEqual(log_action.call_args.kwargs["max_active_ai"],
                         msfs_ai.MAX_ACTIVE_AI)
        self.assertEqual(log_action.call_args.kwargs["spawn_radius_km"],
                         round(msfs_ai.MAX_SPAWN_DISTANCE_KM, 1))
        self.assertEqual(log_action.call_args.kwargs["traffic_query_radius_km"],
                         msfs_ai.AI_TRAFFIC_QUERY_RADIUS_KM)
        self.assertFalse(runner.running)

    def test_despawning_unassigned_dummy_cancels_queued_and_in_flight_spawns(self):
        info = {
            "call": "PENDING1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "alt_geom": 12000,
            "gs": 300.0, "track": 90.0,
        }

        for in_flight in (False, True):
            manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
            manager.spawn_queue = []
            manager.spawning = False
            manager.current_req_id = None
            manager._try_spawn_next = lambda: None
            aircraft = msfs_ai.DummyAircraft(
                SimpleNamespace(_spawn_manager=manager), "A320", info
            )
            self.assertEqual(len(manager.spawn_queue), 1)

            if in_flight:
                manager.spawning = True
                manager.current_req_id = 12345

            with patch.object(msfs_ai, "log_action") as log_action:
                if in_flight:
                    self.assertTrue(msfs_ai.MsfsAiRunner()._discard_dummy(
                        "PENDING1", aircraft, "stale_aircraft"
                    ))
                else:
                    self.assertTrue(aircraft.despawn())

            if in_flight:
                job = manager.spawn_queue[0]
                self.assertTrue(job["_cancel_after_assignment"])
                self.assertEqual(job["_cancel_reason"], "stale_aircraft")
                cancel_events = [
                    call for call in log_action.call_args_list
                    if call.args and call.args[0] == "simconnect.ai_spawn_cancel_requested"
                ]
                self.assertEqual(len(cancel_events), 1)
            else:
                self.assertEqual(manager.spawn_queue, [])

    def test_player_position_reuses_requests_and_converts_heading(self):
        FakeAircraftRequests.instances.clear()
        sim = SimpleNamespace()
        with patch.object(msfs_ai, "AircraftRequests", FakeAircraftRequests, create=True):
            position = msfs_ai.get_player_position(sim)
            second_position = msfs_ai.get_player_position(sim)

        self.assertEqual(position, (52.5, 13.4, 1200.0, 90.0))
        self.assertEqual(second_position, position)
        self.assertEqual(len(FakeAircraftRequests.instances), 1)
        self.assertEqual(FakeAircraftRequests.instances[0].options,
                         (msfs_ai.PLAYER_SIMVAR_CACHE_MS,
                          msfs_ai.PLAYER_SIMVAR_ATTEMPTS))

    def test_persistent_hex_exclusions_remove_current_ai_and_cancel_pending_spawns(self):
        runner = msfs_ai.MsfsAiRunner()
        removed = []
        cancelled = []

        class TrackedAircraft:
            def __init__(self, hex_code):
                self.hex_code = hex_code
                self.spawn_mgr = SimpleNamespace(
                    cancel_queued_spawn=lambda dummy, reason: cancelled.append(
                        (dummy.hex_code, reason)
                    )
                )

            def despawn(self):
                removed.append(self.hex_code)
                return True

        runner.set_ignored_aircraft_hexes(["abc123", "not-hex", "3c6444"])
        self.assertEqual(runner.ignored_aircraft_hexes(), frozenset({"ABC123", "3C6444"}))
        dummies = {
            "A": TrackedAircraft("abc123"),
            "B": TrackedAircraft("deadbeef"),
        }
        runner._remove_ignored_dummy_aircraft(dummies, runner.ignored_aircraft_hexes())

        self.assertEqual(set(dummies), {"B"})
        self.assertEqual(removed, ["abc123"])
        self.assertEqual(cancelled, [("abc123", "ignored_aircraft")])

        runner.set_ignored_aircraft_hexes([])
        self.assertEqual(runner.ignored_aircraft_hexes(), frozenset())

    def test_opensky_position_timestamp_is_mapped_to_local_monotonic_time(self):
        wall_time = 1_700_000_010.0
        info = {
            "time_position": 1_700_000_000.0,
            "seen_pos": 0.0,  # stale cached age must not override the source time
        }
        with patch.object(msfs_ai.time, "monotonic", return_value=500.0):
            with patch.object(msfs_ai.time, "time", return_value=wall_time):
                self.assertAlmostEqual(
                    msfs_ai._position_sample_time(info), 490.0, places=6
                )

    def test_delayed_opensky_position_is_projected_to_current_sim_time(self):
        clock = SimpleNamespace(now=1000.0)
        wall = SimpleNamespace(now=1_700_000_000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        initial = {
            "call": "OSKY1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "alt_geom": 12000,
            "gs": 360.0, "track": 90.0, "baro_rate": 0.0,
            "time_position": wall.now, "seen_pos": 0.0, "messages": 10,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            with patch.object(msfs_ai.time, "time", side_effect=lambda: wall.now):
                aircraft = msfs_ai.DummyAircraft(sim, "A320", initial)
                aircraft.ai_id = 42
                for second in (1001.0, 1002.0):
                    clock.now = second
                    wall.now = 1_700_000_000.0 + second - 1000.0
                    aircraft.interpolate_and_update()
                before = aircraft.current_lon

                delayed_lat, delayed_lon = msfs_ai._project_position(
                    initial["lat"], initial["lon"], 90.0, 360.0, 2.5
                )
                clock.now = 1003.0
                wall.now = 1_700_000_003.0
                delayed = {
                    **initial,
                    "lat": delayed_lat,
                    "lon": delayed_lon,
                    "time_position": 1_700_000_002.5,
                    "seen_pos": 0.5,
                    "messages": 11,
                }
                self.assertTrue(aircraft.update_target(delayed))
                self.assertAlmostEqual(aircraft.last_seen, 1002.5, places=6)
                aircraft.interpolate_and_update()

        self.assertGreater(aircraft.current_lon, before)
        expected_now = msfs_ai._project_position(
            delayed_lat, delayed_lon, 90.0, 360.0, 0.5
        )
        actual_now = aircraft._target_at(1003.0)
        self.assertAlmostEqual(actual_now[1], expected_now[1], places=7)

    def test_telemetry_only_refresh_without_position_age_cannot_rewind_aircraft(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "NOAGE1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "alt_geom": 12000,
            "gs": 360.0, "track": 90.0, "baro_rate": 0.0,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 42
            for second in (1001.0, 1002.0, 1003.0):
                clock.now = second
                aircraft.interpolate_and_update()
            before = aircraft.current_lon
            stale_position_update = {**info, "gs": 330.0, "baro_rate": 300.0}
            clock.now = 1003.1
            self.assertFalse(aircraft.update_target(stale_position_update))
            self.assertEqual(aircraft._reacquire_until, 0.0)
            clock.now = 1004.0
            aircraft.interpolate_and_update()

        self.assertGreater(aircraft.current_lon, before)
        self.assertEqual(aircraft.target_lon, info["lon"])

    def test_ai_position_prediction_is_time_based_and_updates_vertical_attitude(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "DLH123", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "alt_geom": 12000,
            "gs": 360.0, "track": 90.0, "baro_rate": 600.0,
            "seen_pos": 0.0, "messages": 100,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 42
            for second in (1001.0, 1002.0, 1003.0):
                clock.now = second
                aircraft.interpolate_and_update()

        self.assertGreater(aircraft.current_lon, info["lon"])
        self.assertGreater(aircraft.current_pitch, 0.0)
        self.assertTrue(aircraft._currently_predicting)
        self.assertEqual(len(spawn_mgr.positions), 3)
        self.assertEqual(spawn_mgr.positions[-1]["ground_speed"], 360.0)
        self.assertGreater(spawn_mgr.positions[-1]["pitch"], 0.0)

    def test_lost_aircraft_prediction_is_altitude_gated_and_expires_at_two_minutes(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        high_info = {
            "call": "HIGH1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "gs": 350.0, "track": 90.0,
            "seen_pos": 0.0, "messages": 1,
        }
        low_info = {
            "call": "LOW1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 1000, "gs": 120.0, "track": 90.0,
            "seen_pos": 0.0, "messages": 1,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            high = msfs_ai.DummyAircraft(sim, "A320", high_info)
            low = msfs_ai.DummyAircraft(sim, "A320", low_info)
            clock.now = 1030.1
            self.assertFalse(high.should_despawn())
            self.assertTrue(low.should_despawn())
            clock.now = 1119.9
            self.assertFalse(high.should_despawn())
            clock.now = 1120.0
            self.assertTrue(high.should_despawn())

    def test_reacquired_aircraft_turns_toward_live_track_without_position_teleport(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        initial = {
            "call": "TURN1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 18000, "alt_geom": 18000,
            "gs": 360.0, "track": 350.0, "baro_rate": 0.0,
            "seen_pos": 0.0, "messages": 10,
        }
        recovered = {
            **initial, "lat": 50.0, "lon": 8.4,
            "track": 10.0, "messages": 11,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", initial)
            aircraft.ai_id = 99
            for second in (1001.0, 1002.0, 1003.0):
                clock.now = second
                aircraft.interpolate_and_update()
            before = (aircraft.current_lat, aircraft.current_lon)

            self.assertTrue(aircraft.update_target(recovered))
            clock.now = 1004.0
            aircraft.interpolate_and_update()
            correction_km = msfs_ai._haversine_km(
                before[0], before[1], aircraft.current_lat, aircraft.current_lon
            )
            self.assertLess(correction_km, 1.0)
            self.assertAlmostEqual(aircraft.current_heading, 353.0, delta=0.05)
            self.assertGreater(aircraft.current_bank, 0.0)

            for second in range(1005, 1011):
                clock.now = float(second)
                aircraft.interpolate_and_update()
            self.assertLess(abs(msfs_ai._angle_delta(aircraft.current_heading, 10.0)),
                            2.0)

    def test_new_position_time_with_rounded_same_coordinates_keeps_forward_motion(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "ROUND1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "gs": 360.0, "track": 90.0,
            "seen_pos": 2.0, "messages": 1,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 42
            for second in (1001.0, 1002.0):
                clock.now = second
                aircraft.interpolate_and_update()
            before = aircraft.current_lon

            clock.now = 1003.0
            rounded_fix = {**info, "seen_pos": 0.0, "messages": 2}
            self.assertTrue(aircraft.update_target(rounded_fix))
            aircraft.interpolate_and_update()

        self.assertGreater(aircraft.current_lon, before)
        self.assertGreater(aircraft.target_lon, info["lon"])

    def test_duplicate_cached_adsb_row_does_not_extend_dead_reckoning_window(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "CACHE1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "gs": 350.0, "track": 90.0,
            "seen_pos": 0.0, "messages": 1,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            clock.now = 1100.0
            self.assertFalse(aircraft.update_target(dict(info)))
            self.assertEqual(aircraft.last_seen, 1000.0)
            clock.now = 1120.0
            self.assertTrue(aircraft.should_despawn())

    def test_repeated_proxy_age_does_not_extend_dead_reckoning_beyond_two_minutes(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "CACHE3", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "gs": 350.0, "track": 90.0,
            "seen_pos": 0.0, "messages": 1,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            clock.now = 1090.0
            self.assertFalse(aircraft.update_target({**info, "messages": 2}))
            self.assertEqual(aircraft.last_seen, 1000.0)
            clock.now = 1120.0
            self.assertTrue(aircraft.should_despawn())

    def test_stale_cached_adsb_row_does_not_trigger_reacquisition(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "CACHE2", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "gs": 350.0, "track": 90.0,
            "seen_pos": 0.0, "messages": 1,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            clock.now = 1100.0
            stale_row = {**info, "seen_pos": 100.0, "messages": 2}
            self.assertFalse(aircraft.update_target(stale_row))
            self.assertEqual(aircraft.last_seen, 1000.0)
            self.assertEqual(aircraft._reacquire_until, 0.0)

    def test_unconfirmed_ground_report_does_not_switch_generic_ai_to_on_ground(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        airborne_info = {
            "call": "GROUND1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 5000, "alt_geom": 5000, "gs": 120.0,
            "track": 90.0, "baro_rate": 0.0, "seen_pos": 0.0,
            "messages": 1, "on_ground": False,
        }

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", airborne_info)
            aircraft.ai_id = 314
            ground_report = {
                **airborne_info, "lat": 50.0002,
                "on_ground": True, "messages": 2,
            }
            clock.now = 1001.0
            self.assertTrue(aircraft.update_target(ground_report))
            self.assertFalse(aircraft.on_ground)
            clock.now = 1001.5
            aircraft.interpolate_and_update()

        self.assertEqual(aircraft.state, msfs_ai.DummyAircraft.STATE_AIRBORNE)
        self.assertFalse(spawn_mgr.positions[-1]["on_ground"],
                         "only the confirmed arrival handler may place AI on ground")

    def test_parked_aircraft_reapplies_altitude_reporting_on_departure(self):
        manager = FakeSpawnManager()
        transponder_sets = []
        manager.set_aircraft_transponder_altitude = (
            lambda object_id, callsign:
            transponder_sets.append((object_id, callsign)) or True
        )
        ground = {
            "call": "DEPART1", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 0, "gs": 0.0,
            "track": 90.0,
        }
        aircraft = msfs_ai.DummyAircraft(
            SimpleNamespace(_spawn_manager=manager), "A320", ground,
            spawn_mode=msfs_ai.DummyAircraft.STATE_PARKED,
            airport_icao="EDDF",
        )
        aircraft.ai_id = 7005

        aircraft._begin_departure()

        self.assertEqual(aircraft.state, msfs_ai.DummyAircraft.STATE_DEPARTING)
        self.assertEqual(transponder_sets, [(7005, "DEPART1")])
        self.assertTrue(aircraft.transponder_mode_active)

    def test_airborne_dummy_reasserts_transponder_mode_every_30_seconds(self):
        manager = FakeSpawnManager()
        transponder_sets = []
        manager.set_aircraft_transponder_altitude = (
            lambda object_id, callsign:
            transponder_sets.append((object_id, callsign)) or True
        )
        info = {
            "call": "ALTTEST", "lat": 50.0, "lon": 8.0,
            "alt_baro": 12000, "alt_geom": 12000,
            "gs": 250.0, "track": 90.0,
        }
        aircraft = msfs_ai.DummyAircraft(
            SimpleNamespace(_spawn_manager=manager), "A320", info
        )
        aircraft.ai_id = 7006
        clock = [100.0]

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertTrue(aircraft._enable_altitude_reporting(force=True))
            clock[0] += msfs_ai.AI_TRANSPONDER_REASSERT_SEC - 1.0
            self.assertTrue(aircraft._enable_altitude_reporting())
            self.assertEqual(len(transponder_sets), 1)

            clock[0] += 1.0
            self.assertTrue(aircraft._enable_altitude_reporting())

        self.assertEqual(transponder_sets, [
            (7006, "ALTTEST"), (7006, "ALTTEST"),
        ])

    def test_parked_aircraft_can_depart_when_route_arrives_with_duplicate_sample(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "ROUTE1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 0, "alt_geom": 0, "gs": 30.0, "track": 90.0,
            "baro_rate": 0.0, "seen_pos": 0.0, "messages": 1,
        }
        route = {"dest_lat": 51.5, "dest_lon": -0.45, "dest_icao": "EGLL"}

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(
                sim, "A320", info, spawn_mode=msfs_ai.DummyAircraft.STATE_PARKED,
                airport_icao="EDDF",
            )
            self.assertTrue(aircraft.update_target(dict(info), route=route))

        self.assertEqual(aircraft.state, msfs_ai.DummyAircraft.STATE_DEPARTING)
        self.assertEqual(aircraft.rate, msfs_ai.AI_DEPARTURE_CLIMB_RATE_FPM)

    def test_arrival_moves_to_local_taxiway_then_waits_before_removal(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager([318.5, 373.25])
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "DLH123", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 0, "on_ground": True,
            "gs": 12.0, "track": 270.0, "seen_pos": 0.0, "messages": 20,
        }
        target = SimpleNamespace(
            airport_icao="EDDF", latitude=50.001, longitude=8.002,
            elevation_ft=364.0, heading_deg=90.0, distance_m=180.0,
        )

        class TaxiwayIndex:
            def find_nearest(self, airport, lat, lon, heading_deg=None):
                self.lookup = (airport, lat, lon, heading_deg)
                return target

            @staticmethod
            def status(_airport):
                return "loaded"

            @staticmethod
            def error(_airport):
                return None

        taxiways = TaxiwayIndex()
        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 42
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertTrue(aircraft.arrival_taxiway_touchdown_grounded)
            self.assertEqual(len(spawn_mgr.positions), 2)
            self.assertTrue(spawn_mgr.positions[0]["on_ground"])
            self.assertEqual(spawn_mgr.positions[0]["lat"], info["lat"])
            self.assertEqual(spawn_mgr.positions[0]["lon"], info["lon"])
            self.assertEqual(spawn_mgr.positions[0]["ground_speed"], 0)
            self.assertEqual(spawn_mgr.positions[1]["alt"], 318.5)
            self.assertEqual(aircraft.arrival_taxiway_landing_altitude, 318.5)
            self.assertEqual(aircraft.arrival_taxiway_landing_altitude_source,
                             "simconnect_ground_altitude")
            self.assertFalse(aircraft.process_arrival_taxiway(taxiways, now=clock.now))
            self.assertEqual(taxiways.lookup[:3], ("EDDF", 50.0, 8.0))
            self.assertEqual(len(spawn_mgr.positions), 4)
            self.assertEqual(spawn_mgr.positions[2]["object_id"], 42)
            self.assertEqual(spawn_mgr.positions[2]["lat"], target.latitude)
            self.assertTrue(spawn_mgr.positions[3]["on_ground"])
            self.assertEqual(spawn_mgr.positions[3]["ground_speed"], 0)
            self.assertEqual(spawn_mgr.positions[3]["lat"], target.latitude)
            self.assertEqual(spawn_mgr.positions[3]["alt"], 373.25)
            self.assertEqual(aircraft.current_alt, 373.25)
            self.assertEqual([query["latitude"]
                              for query in spawn_mgr.ground_altitude_queries],
                             [info["lat"], target.latitude])
            self.assertFalse(aircraft.should_despawn())

            clock.now += msfs_ai.ARRIVAL_TAXIWAY_DWELL_SEC - 0.1
            self.assertFalse(aircraft.process_arrival_taxiway(taxiways, now=clock.now))
            clock.now += 0.1
            self.assertTrue(aircraft.process_arrival_taxiway(taxiways, now=clock.now))
            aircraft.despawn()

        self.assertEqual(spawn_mgr.removed, [42])

    def test_taxiway_height_failure_restores_verified_touchdown_before_removal(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager([315.0, None, None, None])
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "RESTORE1", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 0, "on_ground": True,
            "gs": 5.0, "track": 90.0,
        }
        target = SimpleNamespace(
            latitude=50.001, longitude=8.002, elevation_ft=364.0,
            heading_deg=90.0, distance_m=180.0,
        )

        class TaxiwayIndex:
            @staticmethod
            def find_nearest(*_args, **_kwargs):
                return target

            @staticmethod
            def status(_airport):
                return "loaded"

            @staticmethod
            def error(_airport):
                return None

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 18
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertFalse(aircraft.process_arrival_taxiway(
                TaxiwayIndex(), now=clock.now
            ))
            clock.now += 1.0
            self.assertFalse(aircraft.process_arrival_taxiway(
                TaxiwayIndex(), now=clock.now
            ))
            clock.now += 1.0
            self.assertFalse(aircraft.process_arrival_taxiway(
                TaxiwayIndex(), now=clock.now
            ))

            restored = spawn_mgr.positions[-1]
            self.assertEqual((restored["lat"], restored["lon"]),
                             (info["lat"], info["lon"]))
            self.assertEqual(restored["alt"], 315.0)
            self.assertTrue(restored["on_ground"])
            self.assertEqual(aircraft.current_alt, 315.0)

            clock.now += msfs_ai.ARRIVAL_TAXIWAY_DWELL_SEC
            self.assertTrue(aircraft.process_arrival_taxiway(
                TaxiwayIndex(), now=clock.now
            ))

    def test_confirmed_touchdown_is_grounded_while_local_scenery_loads(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "LAND1", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 0, "on_ground": True,
            "gs": 8.0, "track": 180.0, "seen_pos": 0.0,
        }

        class LoadingTaxiways:
            @staticmethod
            def find_nearest(*_args, **_kwargs):
                return None

            @staticmethod
            def status(_airport):
                return "loading"

            @staticmethod
            def error(_airport):
                return None

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 73
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertTrue(aircraft.arrival_taxiway_touchdown_grounded)
            self.assertEqual(len(spawn_mgr.positions), 2)
            self.assertEqual(spawn_mgr.positions[-1]["object_id"], 73)
            self.assertEqual(spawn_mgr.positions[-1]["lat"], info["lat"])
            self.assertEqual(spawn_mgr.positions[-1]["lon"], info["lon"])
            self.assertEqual(spawn_mgr.positions[-1]["alt"], 364.0)
            self.assertEqual(spawn_mgr.positions[-1]["ground_speed"], 0)
            self.assertTrue(spawn_mgr.positions[-1]["on_ground"])

            self.assertFalse(aircraft.process_arrival_taxiway(
                LoadingTaxiways(), now=clock.now
            ))
            self.assertEqual(len(spawn_mgr.positions), 2,
                             "do not keep rewriting a grounded touchdown while BGL loads")

    def test_arrival_requires_explicit_ground_confirmation_not_low_speed_heuristic(self):
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "SLOW1", "lat": 50.0, "lon": 8.0,
            "alt_baro": 500, "alt_geom": 500, "gs": 20.0,
            "track": 90.0, "seen_pos": 0.0, "messages": 1,
        }
        aircraft = msfs_ai.DummyAircraft(sim, "A320", info)

        self.assertTrue(msfs_ai.is_on_ground(info))  # legacy heuristic only
        self.assertFalse(msfs_ai.is_explicitly_on_ground(info))
        self.assertFalse(aircraft.begin_arrival_taxiway("EDDF", info))
        self.assertEqual(aircraft.state, msfs_ai.DummyAircraft.STATE_AIRBORNE)

    def test_parked_and_departing_aircraft_are_excluded_from_arrival_taxiway_logic(self):
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        ground = {
            "call": "DEP1", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 0, "on_ground": True,
            "gs": 0.0, "track": 90.0, "seen_pos": 0.0, "messages": 1,
        }
        parked = msfs_ai.DummyAircraft(
            sim, "A320", ground, spawn_mode=msfs_ai.DummyAircraft.STATE_PARKED,
            airport_icao="EDDF",
        )
        departing = msfs_ai.DummyAircraft(sim, "A320", ground)
        departing.state = msfs_ai.DummyAircraft.STATE_DEPARTING

        self.assertFalse(parked.begin_arrival_taxiway("EDDF", ground))
        self.assertFalse(departing.begin_arrival_taxiway("EDDF", ground))
        self.assertEqual(parked.state, msfs_ai.DummyAircraft.STATE_PARKED)
        self.assertEqual(departing.state, msfs_ai.DummyAircraft.STATE_DEPARTING)

    def test_arrival_without_local_taxiway_falls_back_to_touchdown_despawn(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager()
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "NOAPT", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "on_ground": True, "gs": 5.0,
            "track": 90.0,
        }

        class MissingTaxiways:
            @staticmethod
            def find_nearest(*_args, **_kwargs):
                return None

            @staticmethod
            def status(_airport):
                return "not_found"

            @staticmethod
            def error(_airport):
                return None

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            aircraft.ai_id = 7
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertTrue(aircraft.process_arrival_taxiway(MissingTaxiways()))

        self.assertEqual(len(spawn_mgr.positions), 2)
        self.assertTrue(spawn_mgr.positions[-1]["on_ground"])
        self.assertEqual(spawn_mgr.positions[-1]["lat"], info["lat"])
        self.assertEqual(spawn_mgr.positions[-1]["lon"], info["lon"])
        self.assertEqual(spawn_mgr.positions[-1]["alt"], 364.0)
        self.assertEqual(spawn_mgr.ground_altitude_queries[0]["object_id"], 7)

    def test_arrival_is_removed_if_msfs_surface_height_cannot_be_verified(self):
        clock = SimpleNamespace(now=1000.0)
        spawn_mgr = FakeSpawnManager([None, None, None])
        sim = SimpleNamespace(_spawn_manager=spawn_mgr)
        info = {
            "call": "NOHEIGHT", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "alt_geom": 12000.0,
            "on_ground": True, "gs": 5.0, "track": 90.0,
        }
        aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
        aircraft.ai_id = 17

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertFalse(aircraft.arrival_taxiway_touchdown_grounded)
            self.assertIsNone(aircraft.arrival_taxiway_landing_altitude)
            clock.now += 1.0
            self.assertFalse(aircraft.process_arrival_taxiway(None, now=clock.now))
            clock.now += 1.0
            self.assertTrue(aircraft.process_arrival_taxiway(None, now=clock.now))

        self.assertEqual(len(spawn_mgr.ground_altitude_queries),
                         msfs_ai.ARRIVAL_GROUND_QUERY_RETRIES)
        self.assertEqual(len(spawn_mgr.positions), 1,
                         "never apply ADS-B or airport-height fallback as ground")
        self.assertFalse(aircraft.arrival_taxiway_touchdown_grounded)
        self.assertTrue(aircraft.arrival_taxiway_grounding_failed)

    def test_landed_aircraft_waits_for_spawn_assignment_before_cleanup(self):
        clock = SimpleNamespace(now=1000.0)
        sim = SimpleNamespace(_spawn_manager=FakeSpawnManager())
        info = {
            "call": "PEND1", "lat": 50.0, "lon": 8.0,
            "alt_baro": "ground", "on_ground": True, "gs": 0.0,
            "track": 0.0,
        }

        class MissingTaxiways:
            @staticmethod
            def find_nearest(*_args, **_kwargs):
                return None

            @staticmethod
            def status(_airport):
                return "not_found"

            @staticmethod
            def error(_airport):
                return None

        with patch.object(msfs_ai.time, "monotonic", side_effect=lambda: clock.now):
            aircraft = msfs_ai.DummyAircraft(sim, "A320", info)
            self.assertTrue(aircraft.begin_arrival_taxiway("EDDF", info))
            self.assertFalse(aircraft.process_arrival_taxiway(MissingTaxiways()))
            self.assertEqual(aircraft.state, msfs_ai.DummyAircraft.STATE_ARRIVAL_TAXIWAY)
            clock.now += msfs_ai.AISpawnManager.SPAWN_TIMEOUT_SEC + 5.0
            self.assertTrue(aircraft.process_arrival_taxiway(MissingTaxiways()))

    def test_explicit_ground_flag_overrides_inconsistent_altitude_and_speed(self):
        self.assertTrue(msfs_ai.is_on_ground({
            "on_ground": True, "alt_baro": 12000, "alt_geom": 12000, "gs": 200,
        }))
        self.assertFalse(msfs_ai.is_on_ground({
            "on_ground": False, "alt_baro": 0, "alt_geom": 0, "gs": 0,
        }))
        self.assertTrue(msfs_ai.is_explicitly_on_ground({"alt_baro": "ground"}))

    def test_dead_reckoning_crosses_the_antimeridian_on_the_short_path(self):
        position = msfs_ai._project_position(0.0, 179.9, 90.0, 360.0, 120.0)
        self.assertIsNotNone(position)
        self.assertTrue(-180.0 <= position[1] <= 180.0)
        self.assertAlmostEqual(position[1], -179.9002, delta=0.002)

    def test_paused_ai_injection_keeps_player_position_polling_active(self):
        runner = msfs_ai.MsfsAiRunner()
        runner.sm = SimpleNamespace()
        positions = []
        runner.on_own_position = lambda *position: positions.append(position)
        self.assertTrue(runner.ai_injection_enabled)
        self.assertTrue(runner.set_ai_injection_enabled(False))
        self.assertFalse(runner.ai_injection_enabled)

        class StopAfterOnePositionPoll:
            def __init__(self):
                self.checks = 0

            def is_set(self):
                self.checks += 1
                return self.checks > 1

        with patch.object(msfs_ai, "get_player_position",
                          return_value=(52.5, 13.4, 1200.0, 90.0)):
            with patch.object(msfs_ai, "fetch_adsb_traffic") as fetch_traffic:
                with patch.object(msfs_ai, "get_player_on_ground") as get_on_ground:
                    with patch.object(msfs_ai.time, "sleep", return_value=None):
                        with patch.object(msfs_ai, "log_action"):
                            runner._run(StopAfterOnePositionPoll())

        self.assertEqual(positions, [(52.5, 13.4, 1200.0, 90.0)])
        fetch_traffic.assert_not_called()
        get_on_ground.assert_not_called()
        self.assertTrue(runner.set_ai_injection_enabled(True))
        self.assertTrue(runner.ai_injection_enabled)

    def test_invalid_player_position_records_which_simvars_were_available(self):
        sim = SimpleNamespace()
        with patch.object(msfs_ai, "AircraftRequests", FakeAircraftRequests, create=True):
            requests = FakeAircraftRequests(sim)
            requests.values["PLANE_LATITUDE"] = None
            with patch.object(msfs_ai, "AircraftRequests", lambda *_args, **_kwargs: requests,
                              create=True):
                position = msfs_ai.get_player_position(sim)

        self.assertEqual(position, (None, None, 1200.0, None))
        self.assertEqual(sim._ltu_player_position_diagnostics["reason"],
                         "missing_or_out_of_range_position")
        self.assertFalse(sim._ltu_player_position_diagnostics["latitude_available"])
        self.assertTrue(sim._ltu_player_position_diagnostics["longitude_available"])
        self.assertEqual(
            sim._ltu_player_position_diagnostics["received_simvars"],
            {
                "PLANE_LATITUDE": None,
                "PLANE_LONGITUDE": 13.4,
                "PLANE_ALTITUDE": 1200.0,
                "PLANE_HEADING_DEGREES_TRUE": math.pi / 2,
            },
        )
        self.assertEqual(
            sim._ltu_player_position_diagnostics["coordinate_errors"],
            {"PLANE_LATITUDE": "missing"},
        )
        self.assertEqual(
            sim._ltu_player_position_diagnostics["raw_position"],
            {"latitude": None, "longitude": 13.4, "altitude_ft": 1200.0,
             "heading_raw_rad": math.pi / 2},
        )
        self.assertIsNone(
            sim._ltu_player_position_diagnostics["normalized_position"]
        )

    def test_player_position_diagnostics_identify_non_numeric_non_finite_and_range_errors(self):
        for raw_latitude, expected_error in (
            ("not-a-coordinate", "not_numeric"),
            (float("nan"), "non_finite"),
            (91.0, "out_of_range"),
        ):
            sim = SimpleNamespace()
            requests = FakeAircraftRequests(sim)
            requests.values["PLANE_LATITUDE"] = raw_latitude
            with patch.object(msfs_ai, "AircraftRequests", lambda *_args, **_kwargs: requests,
                              create=True):
                position = msfs_ai.get_player_position(sim)

            self.assertIsNone(position[0])
            self.assertEqual(
                sim._ltu_player_position_diagnostics["coordinate_errors"],
                {"PLANE_LATITUDE": expected_error},
            )
            logged_latitude = sim._ltu_player_position_diagnostics["raw_position"]["latitude"]
            if expected_error == "non_finite":
                self.assertTrue(math.isnan(logged_latitude))
            else:
                self.assertEqual(logged_latitude, raw_latitude)

    def test_zero_zero_is_a_valid_geographic_position_not_assumed_to_be_a_spawn_error(self):
        sim = SimpleNamespace()
        requests = FakeAircraftRequests(sim)
        requests.values["PLANE_LATITUDE"] = 0.0
        requests.values["PLANE_LONGITUDE"] = 0.0
        with patch.object(msfs_ai, "AircraftRequests", lambda *_args, **_kwargs: requests,
                          create=True):
            position = msfs_ai.get_player_position(sim)

        self.assertEqual(position[:2], (0.0, 0.0))
        self.assertTrue(sim._ltu_player_position_diagnostics["coordinates_in_range"])
        self.assertEqual(sim._ltu_player_position_diagnostics["coordinate_errors"], {})

    def test_waiting_for_player_position_logs_raw_values_and_throttles_repeats(self):
        runner = msfs_ai.MsfsAiRunner()
        runner.sm = SimpleNamespace()
        diagnostics = {
            "reason": "missing_or_out_of_range_position",
            "raw_position": {
                "latitude": float("nan"),
                "longitude": 13.4,
                "altitude_ft": 1200.0,
                "heading_raw_rad": math.pi / 2,
            },
            "coordinate_errors": {"PLANE_LATITUDE": "non_finite"},
        }

        with patch.object(msfs_ai, "log_action") as log_action:
            with patch("builtins.print") as output:
                runner._report_player_position_unavailable(diagnostics, now=100.0)
                runner._report_player_position_unavailable(diagnostics, now=105.0)
                runner._report_player_position_unavailable(diagnostics, now=110.0)

        lost = [call for call in log_action.call_args_list
                if call.args[0] == "msfs.player_position_lost"]
        waiting = [call for call in log_action.call_args_list
                   if call.args[0] == "msfs.player_position_unavailable"]
        self.assertEqual(len(lost), 1)
        self.assertEqual(len(waiting), 2)
        self.assertEqual(waiting[0].kwargs["wait_sec"], 0.0)
        self.assertEqual(waiting[1].kwargs["wait_sec"], 10.0)
        self.assertEqual(waiting[0].kwargs["raw_position"], diagnostics["raw_position"])
        self.assertEqual(len(output.call_args_list), 2)
        self.assertIn("lat=nan [non_finite]", output.call_args_list[0].args[0])
        self.assertIn("heading_raw_rad=1.5707963267948966", output.call_args_list[0].args[0])

    def test_player_position_recovery_logs_previous_invalid_and_current_valid_position_once(self):
        previous_diagnostics = {
            "reason": "missing_or_out_of_range_position",
            "raw_position": {"latitude": None, "longitude": 13.4},
        }
        current_diagnostics = {
            "reason": "ok",
            "normalized_position": {"latitude": 52.5, "longitude": 13.4},
        }
        runner = msfs_ai.MsfsAiRunner()
        runner.sm = SimpleNamespace(
            _ltu_player_position_diagnostics=current_diagnostics
        )
        runner._position_unavailable_since = 100.0
        runner._position_unavailable_diagnostics = previous_diagnostics

        with patch.object(msfs_ai.time, "time", return_value=112.34):
            with patch.object(msfs_ai, "log_action") as log_action:
                with patch("builtins.print") as output:
                    self.assertTrue(
                        runner._report_player_position_available(52.5, 13.4, 1234.0, 90.0)
                    )
                    self.assertFalse(
                        runner._report_player_position_available(52.5, 13.4, 1234.0, 90.0)
                    )

        log_action.assert_called_once_with(
            "msfs.player_position_recovered",
            unavailable_sec=12.3,
            position={"latitude": 52.5, "longitude": 13.4,
                      "altitude_ft": 1234.0, "heading_deg": 90.0},
            previous_diagnostics=previous_diagnostics,
            diagnostics=current_diagnostics,
        )
        output.assert_called_once()
        self.assertIn("valid again after 12.3s", output.call_args.args[0])
        self.assertIn("alt_ft=1234.0", output.call_args.args[0])
        self.assertIsNone(runner._position_unavailable_since)
        self.assertIsNone(runner._position_unavailable_diagnostics)

    def test_first_valid_player_position_is_reported_once(self):
        runner = msfs_ai.MsfsAiRunner()
        runner.sm = SimpleNamespace(
            _ltu_player_position_diagnostics={
                "reason": "ok",
                "normalized_position": {"latitude": 52.5, "longitude": 13.4},
            }
        )

        with patch.object(msfs_ai, "log_action") as log_action:
            with patch("builtins.print") as output:
                self.assertTrue(
                    runner._report_player_position_available(52.5, 13.4, 1200.0, 90.0)
                )
                self.assertFalse(
                    runner._report_player_position_available(52.5, 13.4, 1200.0, 90.0)
                )

        log_action.assert_called_once_with(
            "msfs.player_position_available",
            position={"latitude": 52.5, "longitude": 13.4,
                      "altitude_ft": 1200.0, "heading_deg": 90.0},
            diagnostics=runner.sm._ltu_player_position_diagnostics,
        )
        output.assert_called_once()
        self.assertIn("Valid player position received", output.call_args.args[0])

    def test_spawn_clamp_uses_coordinates_and_rejects_invalid_positions(self):
        class FakeInitPosition:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.player_lat = 52.0
        manager.player_lon = 13.0
        manager.player_alt = 1000.0
        job = {
            "lat": 53.0, "lon": 13.0, "alt": 20000.0,
            "ground_speed": 250.0, "heading": 90.0,
        }
        with patch.object(msfs_ai, "SIMCONNECT_DATA_INITPOSITION", FakeInitPosition,
                          create=True):
            with patch.object(msfs_ai, "INITPOSITION_AIRSPEED_CRUISE",
                              SimpleNamespace(value=320), create=True):
                position = manager._build_init_position(job)

        self.assertEqual(position.Airspeed, 250)
        self.assertAlmostEqual(
            msfs_ai._haversine_km(manager.player_lat, manager.player_lon,
                                  position.Latitude, position.Longitude),
            msfs_ai.MAX_SPAWN_DISTANCE_KM,
            delta=0.1,
        )

        # Crossing +180/-180 degrees must not interpolate toward Greenwich.
        dateline_lat, dateline_lon = msfs_ai._clamp_near_player(
            0.0, -179.0, 0.0, 179.0
        )
        self.assertGreater(abs(dateline_lon), 178.0)
        self.assertAlmostEqual(
            msfs_ai._haversine_km(0.0, 179.0, dateline_lat, dateline_lon),
            msfs_ai.MAX_SPAWN_DISTANCE_KM,
            delta=0.1,
        )

        with patch.object(msfs_ai, "SIMCONNECT_DATA_INITPOSITION", FakeInitPosition,
                          create=True):
            with patch.object(msfs_ai, "INITPOSITION_AIRSPEED_CRUISE",
                              SimpleNamespace(value=320), create=True):
                with self.assertRaisesRegex(ValueError, "out of range"):
                    manager._build_init_position({**job, "lat": 95.0})

    def test_gate_sync_fallback_uses_exact_ground_position(self):
        class FakeInitPosition:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.player_lat = 50.0
        manager.player_lon = 8.0
        manager.player_alt = 1200.0
        job = {
            "lat": 50.001, "lon": 8.002, "alt": 364.0,
            "ground_speed": 65.0, "heading": 90.0,
            "spawn_mode": "parked", "use_parked_api": False,
        }

        with patch.object(msfs_ai, "SIMCONNECT_DATA_INITPOSITION", FakeInitPosition,
                          create=True):
            position = manager._build_init_position(job)

        self.assertEqual(position.Latitude, job["lat"])
        self.assertEqual(position.Longitude, job["lon"])
        self.assertEqual(position.Altitude, job["alt"])
        self.assertEqual(position.OnGround, 1)
        self.assertEqual(position.Airspeed, 0)

    def test_gate_sync_policy_falls_back_or_blocks_parked_spawns(self):
        reader = SimpleNamespace(
            has_active_gates=lambda airport: airport == "EDDF",
            nearby_gate=lambda *args, **kwargs: None,
        )
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.gate_sync_reader = reader
        job = {
            "spawn_mode": "parked", "use_parked_api": True,
            "airport_icao": "EDDF", "lat": 50.0, "lon": 8.0,
            "allow_coordinate_fallback": True,
        }

        self.assertTrue(manager._apply_gate_sync_spawn_policy(job))
        self.assertFalse(job["use_parked_api"])

        job["use_parked_api"] = True
        job["allow_coordinate_fallback"] = False
        self.assertFalse(manager._apply_gate_sync_spawn_policy(job))
        self.assertIn("blocked", job["_gate_sync_block_reason"])

        job["allow_coordinate_fallback"] = True
        reader.nearby_gate = lambda *args, **kwargs: {
            "id": "A12", "status": "reserved",
        }
        self.assertFalse(manager._apply_gate_sync_spawn_policy(job))

    def test_spawn_clamp_uses_latest_runtime_radius_setting(self):
        original_radius = msfs_ai.MAX_SPAWN_DISTANCE_KM
        try:
            msfs_ai.MAX_SPAWN_DISTANCE_KM = 47.0
            latitude, longitude = msfs_ai._clamp_near_player(0.0, 1.0, 0.0, 0.0)
            self.assertAlmostEqual(
                msfs_ai._haversine_km(0.0, 0.0, latitude, longitude),
                47.0, delta=0.1,
            )
        finally:
            msfs_ai.MAX_SPAWN_DISTANCE_KM = original_radius

    def test_deferred_community_selection_blocks_modelmap_only_spawns(self):
        runner = msfs_ai.MsfsAiRunner(require_aircraft_catalog=True)
        self.assertEqual(runner._catalog_block_reason(None, False),
                         "awaiting_community_selection")

        runner.community_directory = r"C:\MSFS\Community"
        self.assertEqual(runner._catalog_block_reason(None, False), "catalog_loading")
        empty_catalog = SimpleNamespace(titles=[], models={})
        self.assertEqual(runner._catalog_block_reason(empty_catalog, False),
                         "catalog_empty")
        self.assertIsNone(runner._catalog_block_reason(
            SimpleNamespace(titles=["installed"], models={"A320": ["installed"]}), True
        ))

        # Existing no-selection behavior remains available when the startup
        # flow did not defer a Community-folder decision.
        fallback_runner = msfs_ai.MsfsAiRunner()
        self.assertIsNone(fallback_runner._catalog_block_reason(None, False))

    def test_cancelled_arrival_spawn_is_removed_from_queue_or_on_late_assignment(self):
        dummy = SimpleNamespace(ai_id=None, spawn_confirmed=False)
        queued_job = {"dummy": dummy, "tail": "ARRIVE1", "on_result": None}
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.spawn_queue = [queued_job]
        manager.spawning = False
        next_jobs = []
        manager._try_spawn_next = lambda: next_jobs.append(True)

        self.assertEqual(manager.cancel_queued_spawn(dummy, "landed"), "removed")
        self.assertEqual(manager.spawn_queue, [])
        self.assertEqual(next_jobs, [True])

        in_flight_job = {"dummy": dummy, "tail": "ARRIVE1", "title": "A320"}
        manager.spawn_queue = [in_flight_job]
        manager.spawning = True
        manager.current_req_id = 101
        self.assertEqual(manager.cancel_queued_spawn(dummy, "landed"), "in_flight")
        self.assertTrue(in_flight_job["_cancel_after_assignment"])

        manager.pending_by_request = {101: in_flight_job}
        manager.pending_by_send_id = {}
        manager._retired_request_ids = set()
        manager._retired_object_ids = {}
        manager._retired_send_ids = {}
        removed = []
        manager.remove_aircraft = removed.append
        manager._finish_current_spawn = lambda _job: None
        with patch.object(msfs_ai, "log_action"):
            manager._on_object_id(101, 7050)

        self.assertEqual(removed, [7050])
        self.assertEqual(dummy.ai_id, 7050)
        self.assertEqual(manager._retired_object_ids, {101: 7050})

    def test_ex1_timeout_retries_once_with_legacy_and_retires_old_ids(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager._has_legacy_api = True
        manager._prefer_legacy_api = False
        manager.pending_by_request = {}
        manager.pending_by_send_id = {}
        manager._retired_request_ids = set()
        manager._retired_object_ids = {}
        manager._retired_send_ids = {}
        manager.spawn_queue = []
        manager.spawning = True
        manager.current_req_id = 100
        manager.spawn_started_at = 123.0
        retry_calls = []
        removed = []
        manager._try_spawn_next = lambda: retry_calls.append(True)
        manager.remove_aircraft = removed.append
        job = {
            "_spawn_api": "ex1", "_legacy_retry_attempted": False,
            "tail": "TEST1", "title": "Test Aircraft",
            "dummy": SimpleNamespace(ai_id=None),
        }
        manager.spawn_queue.append(job)
        manager.pending_by_request[100] = job
        manager.pending_by_send_id.update({501: 100, 502: 100})

        with patch.object(msfs_ai, "log_action"):
            self.assertTrue(manager._retry_legacy_spawn(
                job, "timeout waiting for object id", 100
            ))

        self.assertTrue(job["_legacy_retry_attempted"])
        self.assertTrue(job["_force_legacy_api"])
        self.assertTrue(manager._prefer_legacy_api)
        self.assertFalse(manager.spawning)
        self.assertIsNone(manager.current_req_id)
        self.assertNotIn(100, manager.pending_by_request)
        self.assertEqual(manager.pending_by_send_id, {})
        self.assertEqual(manager._retired_request_ids, {100})
        self.assertEqual(manager._retired_send_ids, {501: 100, 502: 100})
        self.assertEqual(retry_calls, [True])

        # A late EX1 assignment must be removed without consuming the new
        # legacy request or disturbing its queue entry.
        manager.current_req_id = 101
        manager.spawning = True
        manager.pending_by_request[101] = job
        with patch.object(msfs_ai, "log_action"):
            manager._on_object_id(100, 7001)
        self.assertEqual(removed, [7001])
        self.assertEqual(manager.current_req_id, 101)
        self.assertIn(101, manager.pending_by_request)

    def test_duplicate_assignment_keeps_the_confirmed_object(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.pending_by_request = {}
        manager.pending_by_send_id = {}
        manager._retired_request_ids = set()
        manager._retired_object_ids = {}
        manager._retired_send_ids = {}
        manager.current_req_id = 100
        manager.spawning = True
        manager.spawn_queue = []
        removed = []
        transponder_sets = []
        manager.remove_aircraft = removed.append
        manager.set_aircraft_transponder_altitude = (
            lambda object_id, callsign=None:
            transponder_sets.append((object_id, callsign))
        )
        manager._notify_spawn_result = lambda *_args: None
        manager._finish_current_spawn = lambda *_args: None
        dummy = SimpleNamespace(ai_id=None, spawn_confirmed=False)
        job = {"dummy": dummy, "tail": "TEST1", "spawn_mode": "airborne"}
        manager.spawn_queue.append(job)
        manager.pending_by_request[100] = job

        with patch.object(msfs_ai, "log_action"):
            manager._on_object_id(100, 7001)
            manager._on_object_id(100, 7001)
            manager._on_object_id(100, 7002)

        self.assertEqual(dummy.ai_id, 7001)
        self.assertEqual(manager._retired_object_ids[100], 7001)
        self.assertEqual(removed, [7002])
        self.assertEqual(transponder_sets, [(7001, "TEST1")])

    def test_parked_spawn_does_not_force_airborne_transponder_mode(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        transponder_sets = []
        dummy = SimpleNamespace(ai_id=None, spawn_confirmed=False)
        job = {"dummy": dummy, "tail": "PARKED1", "spawn_mode": "parked"}
        manager.pending_by_request = {101: job}
        manager.pending_by_send_id = {}
        manager._retired_request_ids = set()
        manager._retired_object_ids = {}
        manager._retired_send_ids = {}
        manager.spawn_queue = [job]
        manager.current_req_id = 101
        manager.spawning = True
        manager.set_aircraft_transponder_altitude = (
            lambda object_id, callsign=None:
            transponder_sets.append((object_id, callsign))
        )
        manager._notify_spawn_result = lambda *_args: None
        manager._finish_current_spawn = lambda *_args: None

        with patch.object(msfs_ai, "log_action"):
            manager._on_object_id(101, 7003)

        self.assertEqual(dummy.ai_id, 7003)
        self.assertEqual(transponder_sets, [])

    def test_live_parked_aircraft_enable_altitude_reporting(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        transponder_sets = []
        dummy = SimpleNamespace(
            ai_id=None, spawn_confirmed=False, transponder_mode_active=False
        )
        job = {
            "dummy": dummy, "tail": "DEPART1", "spawn_mode": "parked",
            "report_altitude": True,
        }
        manager.pending_by_request = {102: job}
        manager.pending_by_send_id = {}
        manager._retired_request_ids = set()
        manager._retired_object_ids = {}
        manager._retired_send_ids = {}
        manager.spawn_queue = [job]
        manager.current_req_id = 102
        manager.spawning = True
        manager.set_aircraft_transponder_altitude = (
            lambda object_id, callsign=None:
            transponder_sets.append((object_id, callsign)) or True
        )
        manager._notify_spawn_result = lambda *_args: None
        manager._finish_current_spawn = lambda *_args: None

        with patch.object(msfs_ai, "log_action"):
            manager._on_object_id(102, 7004)

        self.assertEqual(dummy.ai_id, 7004)
        self.assertEqual(transponder_sets, [(7004, "DEPART1")])
        self.assertTrue(dummy.transponder_mode_active)

    def test_late_ex1_exception_does_not_fail_current_legacy_request(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.pending_by_request = {101: {"tail": "CURRENT", "title": "Current"}}
        manager.pending_by_send_id = {601: 101}
        manager._retired_send_ids = {501: 100}
        manager.current_req_id = 101
        manager.spawning = True
        exception = SimpleNamespace(dwException=1, UNKNOWN_SENDID=501, dwSendID=599)

        with patch.object(msfs_ai, "log_action"):
            manager._on_exception(exception)

        self.assertEqual(manager.current_req_id, 101)
        self.assertIn(101, manager.pending_by_request)
        self.assertEqual(manager.pending_by_send_id, {601: 101})
        self.assertEqual(manager._retired_send_ids, {})

    def test_unmatched_simconnect_exception_does_not_fail_current_spawn(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.pending_by_request = {101: {"tail": "CURRENT", "title": "Current"}}
        manager.pending_by_send_id = {601: 101}
        manager._retired_send_ids = {}
        manager.current_req_id = 101
        manager.spawning = True
        exception = SimpleNamespace(dwException=1, UNKNOWN_SENDID=0, dwSendID=999)

        with patch.object(msfs_ai, "log_action"):
            manager._on_exception(exception)

        self.assertEqual(manager.current_req_id, 101)
        self.assertIn(101, manager.pending_by_request)
        self.assertEqual(manager.pending_by_send_id, {601: 101})

    def test_position_setter_preserves_on_ground_for_taxiway_relocation(self):
        class FakeInitPosition:
            def __init__(self, **fields):
                self.fields = fields

        set_data = FakeCFunction()
        sim = SimpleNamespace(
            dll=SimpleNamespace(SetDataOnSimObject=set_data),
            hSimConnect="handle", IsHR=lambda result, _expected: True,
        )
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        manager.sm = sim
        manager.pos_def_id = SimpleNamespace(value=9)
        manager._ensure_position_definition = lambda: True

        with patch.object(msfs_ai, "SIMCONNECT_DATA_INITPOSITION",
                          FakeInitPosition, create=True):
            with patch.object(msfs_ai, "DWORD", lambda value: value):
                with patch.object(msfs_ai, "sizeof", lambda _value: 1):
                    with patch.object(msfs_ai, "pointer", lambda value: value):
                        self.assertTrue(manager.set_aircraft_position(
                            42, 50.0, 8.0, 364.0, 90.0,
                            ground_speed=0, on_ground=True,
                        ))

        init_position = set_data.last_args[-1]
        self.assertEqual(init_position.fields["OnGround"], 1)
        self.assertEqual(init_position.fields["Airspeed"], 0)
        self.assertEqual(init_position.fields["Altitude"], 364.0)

    def test_ai_transponder_is_set_to_altitude_reporting_mode(self):
        definitions = []
        set_data = FakeCFunction()
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)

        def add_definition(*args):
            definitions.append(args)
            return 0

        manager.sm = SimpleNamespace(
            hSimConnect="handle",
            dll=SimpleNamespace(
                AddToDataDefinition=add_definition,
                SetDataOnSimObject=set_data,
            ),
            new_def_id=lambda: SimpleNamespace(value=17),
            IsHR=lambda result, expected: result == expected,
        )
        manager.transponder_state_def_id = None

        with (
            patch.object(msfs_ai, "SIMCONNECT_AVAILABLE", True),
            patch.object(msfs_ai, "SIMCONNECT_DATATYPE",
                         SimpleNamespace(SIMCONNECT_DATATYPE_INT32=1),
                         create=True),
            patch.object(msfs_ai, "SIMCONNECT_UNUSED", 0xFFFFFFFF, create=True),
            patch.object(msfs_ai, "DWORD", lambda value: value),
            patch.object(msfs_ai, "log_action"),
        ):
            self.assertTrue(manager.set_aircraft_transponder_altitude(42, "TEST1"))

        self.assertEqual(len(definitions), 1)
        self.assertEqual(definitions[0][2:6], (
            b"TRANSPONDER STATE:1", b"Enum", 1, 0,
        ))
        self.assertEqual(definitions[0][-1], 0xFFFFFFFF)
        self.assertEqual(set_data.last_args[1:6], (17, 42, 0, 0, 4))
        self.assertEqual(set_data.last_args[6].contents.value,
                         msfs_ai.AI_TRANSPONDER_STATE_ALTITUDE)

    def test_simconnect_ground_altitude_query_reads_surface_at_ai_object_position(self):
        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        definitions = []
        request_calls = []
        response_position = {"latitude": 50.0, "longitude": 8.0}

        def add_definition(*args):
            definitions.append(args)
            return 0

        def request_data(*args):
            request_calls.append(args)
            request_id = int(args[1].value)
            define_id = int(args[2])
            object_id = int(args[3].value)
            response = SimpleNamespace(
                dwRequestID=request_id,
                dwObjectID=object_id,
                dwDefineID=define_id,
                dwDefineCount=3,
                dwData=(ctypes.c_double * 3)(
                    247.65, response_position["latitude"],
                    response_position["longitude"],
                ),
            )
            manager._on_simobject_data(response)
            return 0

        manager.sm = SimpleNamespace(
            hSimConnect="handle",
            dll=SimpleNamespace(
                AddToDataDefinition=add_definition,
                RequestDataOnSimObject=request_data,
            ),
            new_def_id=lambda: SimpleNamespace(value=71),
            new_request_id=lambda: SimpleNamespace(value=81),
            IsHR=lambda result, expected: result == expected,
        )
        manager.ground_altitude_def_id = None
        manager._ground_altitude_requests = {}
        manager._ground_altitude_lock = msfs_ai.threading.Lock()

        with (
            patch.object(msfs_ai, "SIMCONNECT_AVAILABLE", True),
            patch.object(msfs_ai, "SIMCONNECT_DATATYPE",
                         SimpleNamespace(SIMCONNECT_DATATYPE_FLOAT64=4),
                         create=True),
            patch.object(msfs_ai, "SIMCONNECT_PERIOD",
                         SimpleNamespace(SIMCONNECT_PERIOD_ONCE=1),
                         create=True),
            patch.object(msfs_ai, "SIMCONNECT_DATA_REQUEST_FLAG",
                         SimpleNamespace(
                             SIMCONNECT_DATA_REQUEST_FLAG_DEFAULT=0
                         ), create=True),
            patch.object(msfs_ai, "SIMCONNECT_UNUSED", 0xFFFFFFFF,
                         create=True),
            patch.object(msfs_ai, "log_action"),
        ):
            self.assertAlmostEqual(manager.query_ground_altitude_ft(
                42, 50.0, 8.0, timeout=0.2
            ), 812.5, places=3)

            self.assertEqual(
                [call[2] for call in definitions],
                [b"GROUND ALTITUDE", b"PLANE LATITUDE", b"PLANE LONGITUDE"],
            )
            self.assertEqual(
                [call[3] for call in definitions],
                [b"Meters", b"Degrees", b"Degrees"],
            )
            self.assertEqual(int(request_calls[0][3].value), 42)
            self.assertEqual(request_calls[0][4], 1)

            response_position["latitude"] = 50.02
            self.assertIsNone(manager.query_ground_altitude_ft(
                42, 50.0, 8.0, timeout=0.2
            ), "reject a ground sample from a different SimObject location")

    def test_simconnect_object_data_dispatch_completes_ground_altitude_request(self):
        class FakeRecvSimObjectData(ctypes.Structure):
            _fields_ = [
                ("dwSize", ctypes.c_uint32),
                ("dwVersion", ctypes.c_uint32),
                ("dwID", ctypes.c_uint32),
                ("dwRequestID", ctypes.c_uint32),
                ("dwObjectID", ctypes.c_uint32),
                ("dwDefineID", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32),
                ("dwentrynumber", ctypes.c_uint32),
                ("dwoutof", ctypes.c_uint32),
                ("dwDefineCount", ctypes.c_uint32),
                ("dwData", ctypes.c_double * 3),
            ]

        manager = msfs_ai.AISpawnManager.__new__(msfs_ai.AISpawnManager)
        result = {
            "object_id": 42, "latitude": 50.0, "longitude": 8.0,
            "event": msfs_ai.threading.Event(), "altitude_ft": None,
            "error": "",
        }
        manager._ground_altitude_requests = {501: result}
        manager._ground_altitude_lock = msfs_ai.threading.Lock()
        manager.ground_altitude_def_id = SimpleNamespace(value=71)
        manager._dispatch_callback_count = 0
        manager._dispatch_assignment_count = 0
        manager._dispatch_exception_count = 0
        manager._has_ex1_api = False
        manager._has_legacy_api = False
        manager.sm = SimpleNamespace(
            my_dispatch_proc=lambda *_args: None,
            dll=SimpleNamespace(DispatchProc=lambda callback: callback),
        )
        packet = FakeRecvSimObjectData(
            dwSize=0, dwVersion=0, dwID=8,
            dwRequestID=501, dwObjectID=42, dwDefineID=71,
            dwFlags=0, dwentrynumber=0, dwoutof=1, dwDefineCount=3,
            dwData=(ctypes.c_double * 3)(30.48, 50.0, 8.0),
        )
        recv_ids = SimpleNamespace(
            SIMCONNECT_RECV_ID_ASSIGNED_OBJECT_ID=12,
            SIMCONNECT_RECV_ID_EXCEPTION=1,
            SIMCONNECT_RECV_ID_SIMOBJECT_DATA=8,
        )

        with (
            patch.object(msfs_ai, "SIMCONNECT_RECV_ID", recv_ids, create=True),
            patch.object(msfs_ai, "SIMCONNECT_RECV_SIMOBJECT_DATA",
                         FakeRecvSimObjectData, create=True),
            patch.object(msfs_ai, "log_action"),
        ):
            manager._patch_dispatch()
            manager.sm.my_dispatch_proc(ctypes.pointer(packet), 0, None)

        self.assertTrue(result["event"].is_set())
        self.assertAlmostEqual(result["altitude_ft"], 100.0, places=4)
        self.assertEqual(result["object_latitude"], 50.0)
        self.assertEqual(result["object_longitude"], 8.0)

    def test_spawn_api_passes_init_position_by_value(self):
        class FakeInitPosition:
            pass

        for api_name, binder_name, wrapper_name, call_args in (
            ("SimConnect_AICreateNonATCAircraft_EX1", "_ensure_ex1_api",
             "AICreateNonATCAircraft_EX1", ("handle", b"model", b"", b"tail")),
            ("SimConnect_AICreateNonATCAircraft", "_ensure_legacy_spawn_api",
             "AICreateNonATCAircraft", ("handle", b"model", b"tail")),
        ):
            with self.subTest(api=api_name):
                native_fn = FakeCFunction()
                sim = SimpleNamespace(dll=SimpleNamespace(
                    SimConnect=SimpleNamespace(**{api_name: native_fn})
                ))
                with patch.object(msfs_ai, "SIMCONNECT_DATA_INITPOSITION",
                                  FakeInitPosition, create=True):
                    self.assertTrue(getattr(msfs_ai, binder_name)(sim))
                    init_pos = FakeInitPosition()
                    getattr(sim.dll, wrapper_name)(*call_args, init_pos, 17)

                self.assertIs(native_fn.argtypes[-2], FakeInitPosition)
                self.assertIs(native_fn.last_args[-2], init_pos)

    def test_ex1_parked_api_binds_title_livery_tail_airport(self):
        native_fn = FakeCFunction()
        sim = SimpleNamespace(dll=SimpleNamespace(SimConnect=SimpleNamespace(
            SimConnect_AICreateParkedATCAircraft_EX1=native_fn
        )))

        self.assertTrue(msfs_ai._ensure_parked_ex1_api(sim))
        sim.dll.AICreateParkedATCAircraft_EX1(
            "handle", b"model", b"", b"tail", b"EDDF", 19
        )

        self.assertEqual(native_fn.last_args,
                         ("handle", b"model", b"", b"tail", b"EDDF", 19))

    def test_spawn_manager_keeps_position_path_when_ai_spawn_is_unavailable(self):
        sim = SimpleNamespace(
            dll=SimpleNamespace(SimConnect=SimpleNamespace(),
                                DispatchProc=lambda callback: callback),
            my_dispatch_proc=lambda *_args: None,
        )
        recv_ids = SimpleNamespace(
            SIMCONNECT_RECV_ID_ASSIGNED_OBJECT_ID=1,
            SIMCONNECT_RECV_ID_EXCEPTION=2,
        )
        with patch.object(msfs_ai, "SIMCONNECT_RECV_ID", recv_ids, create=True):
            manager = msfs_ai.AISpawnManager(sim)

        self.assertFalse(manager._has_ex1_api)
        self.assertFalse(manager._has_legacy_api)
        self.assertIs(sim.my_dispatch_proc_rd, sim.my_dispatch_proc)

    def test_player_on_ground_fallback_converts_ground_altitude_meters_to_feet(self):
        sim = SimpleNamespace()
        requests = FakeAircraftRequests(sim)
        requests.values.update({
            "SIM_ON_GROUND": "1",
            "GROUND_ALTITUDE": 1200.0,
            "GROUND_VELOCITY": 0.0,
        })
        sim._ltu_aircraft_requests = requests
        self.assertTrue(msfs_ai.get_player_on_ground(sim))

        requests.values["SIM_ON_GROUND"] = None
        # 1,200 ft in PLANE_ALTITUDE is about 365.76 m in GROUND_ALTITUDE.
        # Comparing the raw numbers would misclassify both of these cases.
        self.assertFalse(msfs_ai.get_player_on_ground(sim))
        requests.values["GROUND_ALTITUDE"] = 365.76
        self.assertTrue(msfs_ai.get_player_on_ground(sim))

    def test_airport_and_simvar_value_normalization(self):
        self.assertEqual(msfs_ai.normalize_airport_icao(b" eddf "), "EDDF")
        self.assertEqual(msfs_ai.normalize_airport_icao("kjfk"), "KJFK")
        self.assertEqual(msfs_ai.normalize_airport_icao("Frankfurt"), "")
        self.assertTrue(msfs_ai.parse_sim_bool("1"))
        self.assertFalse(msfs_ai.parse_sim_bool(0))
        self.assertIsNone(msfs_ai.parse_sim_bool("unknown"))

    def test_only_fills_on_ground_and_stops_after_failed_parked_spawn(self):
        manager = FakeSpawnManager()
        filler = msfs_ai.ParkedFillerController(manager, max_aircraft=3)
        filler.set_airport("EDDF")

        filler.tick(on_ground=False, lat=50.0, lon=8.0)
        self.assertEqual(manager.jobs, [])

        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertEqual(len(manager.jobs), 1)
        first = manager.jobs[0]
        self.assertEqual(first["spawn_mode"], "parked")
        self.assertEqual(first["airport_icao"], "EDDF")
        self.assertTrue(first["tail"].startswith("LTUPARK"))
        first["dummy"].ai_id = 101
        first["on_result"](True, "")

        # Process success and request the next static aircraft.
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertEqual(filler.spawned_count, 1)
        self.assertEqual(len(manager.jobs), 2)

        second = manager.jobs[1]
        second["on_result"](False, "no free parking position")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertTrue(filler.exhausted)
        self.assertEqual(len(manager.jobs), 2)

    def test_gate_sync_reservations_pause_fillers_and_remove_active_objects(self):
        class GateReader:
            blocked = False

            def has_active_gates(self, _airport):
                return self.blocked

            def gates_for_airport(self, _airport):
                return [{"id": "A12"}] if self.blocked else []

        manager = FakeSpawnManager()
        reader = GateReader()
        filler = msfs_ai.ParkedFillerController(
            manager, max_aircraft=1, gate_sync_reader=reader
        )
        filler.set_airport("EDDF")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        job = manager.jobs[0]
        job["dummy"].ai_id = 505
        job["on_result"](True, "")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertEqual(filler.spawned_count, 1)

        reader.blocked = True
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertTrue(filler._blocked_by_gate_sync)
        self.assertEqual(manager.removed, [505])
        self.assertEqual(len(manager.jobs), 1)

        reader.blocked = False
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertFalse(filler._blocked_by_gate_sync)
        self.assertEqual(len(manager.jobs), 2)

    def test_new_reservation_discards_an_in_flight_filler(self):
        class GateReader:
            blocked = False

            def has_active_gates(self, _airport):
                return self.blocked

            def gates_for_airport(self, _airport):
                return [{"id": "B5"}] if self.blocked else []

        manager = FakeSpawnManager()
        reader = GateReader()
        filler = msfs_ai.ParkedFillerController(
            manager, max_aircraft=1, gate_sync_reader=reader
        )
        filler.set_airport("EDDF")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        pending = manager.jobs[0]

        reader.blocked = True
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        pending["dummy"].ai_id = 606
        pending["on_result"](True, "")

        self.assertEqual(manager.removed, [606])
        self.assertEqual(filler.spawned_count, 0)
        self.assertEqual(len(manager.jobs), 1)

    def test_airport_change_removes_previous_fillers_and_discards_stale_success(self):
        manager = FakeSpawnManager()
        filler = msfs_ai.ParkedFillerController(manager, max_aircraft=2)
        filler.set_airport("EDDF")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)

        pending = manager.jobs[0]
        filler.set_airport("KJFK")
        pending["dummy"].ai_id = 202
        pending["on_result"](True, "")
        self.assertEqual(manager.removed, [202])

        filler.tick(on_ground=True, lat=40.6, lon=-73.8)
        self.assertEqual(len(manager.jobs), 2)
        self.assertEqual(manager.jobs[1]["airport_icao"], "KJFK")

        current = manager.jobs[1]
        current["dummy"].ai_id = 303
        current["on_result"](True, "")
        filler.tick(on_ground=True, lat=40.6, lon=-73.8)
        filler.set_airport("KLAX")
        self.assertIn(303, manager.removed)

    def test_safety_cap_prevents_unbounded_fill(self):
        manager = FakeSpawnManager()
        filler = msfs_ai.ParkedFillerController(manager, max_aircraft=1)
        filler.set_airport("EDDF")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        job = manager.jobs[0]
        job["dummy"].ai_id = 404
        job["on_result"](True, "")
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        filler.tick(on_ground=True, lat=50.0, lon=8.0)
        self.assertEqual(filler.spawned_count, 1)
        self.assertEqual(len(manager.jobs), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
