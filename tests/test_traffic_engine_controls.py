import os
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import traffic_core


def test_clear_cache_invalidates_results_that_started_before_restart():
    generation = traffic_core._traffic_cache_generation()
    stale_aircraft = [{"flight": "STALE1", "hex": "abc123"}]
    assert traffic_core._store_traffic_cache(stale_aircraft, generation)
    assert traffic_core._read_traffic_cache() == stale_aircraft

    traffic_core.clear_cached_traffic()

    assert not traffic_core._store_traffic_cache(stale_aircraft, generation)
    assert traffic_core._read_traffic_cache() == []
    assert traffic_core._read_traffic_cache(generation) == []


def test_clear_all_and_restart_discards_an_old_inflight_poll_response():
    first_poll_started = threading.Event()
    second_poll_started = threading.Event()
    release_first_poll = threading.Event()
    calls_lock = threading.Lock()
    calls = 0

    stale_aircraft = {
        "flight": "STALE1", "hex": "abc123", "lat": 50.0, "lon": 8.0,
        "alt_baro": 12000, "gs": 350, "track": 90,
    }

    def fetcher(*_args):
        nonlocal calls
        with calls_lock:
            calls += 1
            call = calls
        if call == 1:
            first_poll_started.set()
            release_first_poll.wait(2.0)
            return [stale_aircraft]
        if call == 2:
            second_poll_started.set()
        return []

    engine = traffic_core.TrafficEngine(fetcher=fetcher)
    engine.options["refresh_interval_sec"] = 60.0
    engine.on_state = lambda _state: None
    try:
        engine.start(None)
        assert first_poll_started.wait(1.0)

        engine.clear_all_and_restart()
        assert second_poll_started.wait(1.0)
        release_first_poll.set()
        time.sleep(0.05)

        assert engine.running is True
        assert engine.state()["aircraft"] == []
        assert engine._last_info == {}
        assert engine._markers == {}
    finally:
        release_first_poll.set()
        engine.stop()
