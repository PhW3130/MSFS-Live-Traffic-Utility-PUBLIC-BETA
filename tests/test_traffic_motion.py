"""Tests for smoothed live-map motion and short ADS-B position prediction."""

import math
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import traffic_core


def aircraft(**overrides):
    data = {
        "flight": "DLH123",
        "hex": "3c1234",
        "lat": 50.0,
        "lon": 8.0,
        "alt_baro": 12000,
        "alt_geom": 12100,
        "gs": 360,
        "track": 90,
    }
    data.update(overrides)
    return traffic_core.parse_adsb(data)


def _with_clock(monkeypatch, start=1000.0):
    clock = SimpleNamespace(now=float(start))
    monkeypatch.setattr(traffic_core.time, "time", lambda: clock.now)
    monkeypatch.setattr(traffic_core.time, "monotonic", lambda: clock.now)
    return clock


def test_dead_reckoning_uses_last_speed_and_track_and_wraps_longitude():
    info = {"lat": 0.0, "lon": 179.9, "gs": 360.0, "track": 90.0}

    position = traffic_core._dead_reckoned_position(info, 120.0)

    assert position is not None
    assert math.isclose(position[0], 0.0, abs_tol=1e-8)
    assert -180.0 <= position[1] <= 180.0
    assert math.isclose(position[1], -179.9002, abs_tol=0.002)
    assert traffic_core._dead_reckoned_position(
        {**info, "track": None}, 10.0
    ) is None
    assert traffic_core._dead_reckoned_position(
        {**info, "gs": 1500.0}, 10.0
    ) is None


def test_airborne_aircraft_keeps_moving_for_at_most_two_minutes(monkeypatch):
    clock = _with_clock(monkeypatch)
    engine = traffic_core.TrafficEngine()
    engine.options["show_all"] = True
    initial = aircraft()
    engine._process([initial])
    last_seen = engine._last_seen["DLH123"]

    clock.now += 60.0
    engine._process([])
    marker = engine.state()["aircraft"][0]
    expected = traffic_core._dead_reckoned_position(initial, 60.0)
    assert marker["predicted"] is True
    assert math.isclose(marker["lat"], expected[0], abs_tol=1e-8)
    assert math.isclose(marker["lon"], expected[1], abs_tol=1e-8)
    assert engine._last_seen["DLH123"] == last_seen  # predictions do not extend the timer

    clock.now = 1119.9
    engine._process([])
    assert engine.state()["aircraft"][0]["predicted"] is True

    clock.now = 1120.0
    assert engine.state()["aircraft"] == []  # hide at the exact two-minute limit
    clock.now = 1120.01
    engine._process([])
    assert engine.state()["aircraft"] == []
    assert "DLH123" not in engine._last_info


def test_returning_adsb_data_replaces_prediction_with_live_position(monkeypatch):
    clock = _with_clock(monkeypatch)
    engine = traffic_core.TrafficEngine()
    engine.options["show_all"] = True
    engine._process([aircraft()])

    clock.now += 35.0
    engine._process([])
    assert engine.state()["aircraft"][0]["predicted"] is True

    live = aircraft(lat=50.4, lon=8.7, gs=410, track=110)
    clock.now += 2.0
    engine._process([live])
    marker = engine.state()["aircraft"][0]

    assert marker["predicted"] is False
    assert marker["lat"] == live["lat"]
    assert marker["lon"] == live["lon"]
    assert engine._last_seen["DLH123"] == clock.now


def test_aircraft_at_or_below_1000_feet_keeps_existing_short_stale_timeout(monkeypatch):
    clock = _with_clock(monkeypatch)
    engine = traffic_core.TrafficEngine()
    engine.options["show_all"] = True
    engine._process([aircraft(alt_baro=1000, alt_geom=1000)])

    clock.now += 5.0
    engine._process([])
    marker = engine.state()["aircraft"][0]
    assert marker["predicted"] is False
    assert marker["lat"] == 50.0
    assert marker["lon"] == 8.0

    clock.now += engine.STALE_TIMEOUT
    engine._process([])
    assert engine.state()["aircraft"] == []
