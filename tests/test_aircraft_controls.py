from unittest.mock import patch

import pytest

import aircraft_controls as controls


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def test_aircraft_hex_validation_and_list_normalization():
    assert controls.normalize_aircraft_hex(" 3c6444 ") == "3C6444"
    assert controls.normalize_aircraft_hex("ABCD1234") == "ABCD1234"
    assert controls.normalize_aircraft_hex("bad-hex") == ""
    assert controls.normalize_aircraft_hex(True) == ""
    assert controls.normalize_aircraft_hexes(["abc123", "ABC123", "not hex", 123]) == [
        "123", "ABC123",
    ]
    assert controls.normalize_aircraft_hexes("3c6444") == ["3C6444"]


def test_control_payload_is_sanitized_and_clear_command_uses_proxy_clock():
    state = controls.normalize_control_state({
        "ok": True,
        "revision": "4",
        "ignored_hex": ["abc123", "bad!", "ABC123"],
        "clear_generation": 2,
        "clear_issued_at": 1000,
        "now": 1020,
    })
    assert state == {
        "revision": 4,
        "ignored_hex": ["ABC123"],
        "clear_generation": 2,
        "clear_issued_at": 1000,
        "server_now": 1020,
    }
    assert controls.clear_command_is_recent(state)
    assert not controls.clear_command_is_recent({**state, "server_now": 1121})
    assert not controls.clear_command_is_recent({**state, "server_now": 980})
    assert controls.normalize_control_state({"ok": False}) is None


def test_fetch_uses_configured_proxy_and_optional_token_header():
    calls = []

    class FakeRequester:
        @staticmethod
        def get(url, headers, timeout):
            calls.append((url, headers, timeout))
            return FakeResponse({
                "ok": True, "revision": 1, "ignored_hex": ["3c6444"],
                "clear_generation": 0, "clear_issued_at": 0, "now": 500,
            })

    with patch.object(controls.traffic_core, "proxy_preferences", return_value={
        "enabled": True, "url": "https://proxy.example/index.php?tenant=a",
        "token": "private-token",
    }):
        result = controls.fetch_global_control_state(FakeRequester)

    assert result["ignored_hex"] == ["3C6444"]
    assert calls[0][0] == "https://proxy.example/index.php?tenant=a&action=controls"
    assert calls[0][1]["X-LTU-Token"] == "private-token"
    assert calls[0][2] == controls.CONTROL_HTTP_TIMEOUT_SEC


def test_fetch_is_skipped_when_proxy_is_disabled_or_missing():
    with patch.object(controls.traffic_core, "proxy_preferences", return_value={
        "enabled": False, "url": "https://proxy.example/index.php", "token": "",
    }), patch.object(controls.requests, "get") as get:
        assert controls.fetch_global_control_state() is None
        get.assert_not_called()

    with patch.object(controls.traffic_core, "proxy_preferences", return_value={
        "enabled": True, "url": "", "token": "",
    }), patch.object(controls.requests, "get") as get:
        assert controls.fetch_global_control_state() is None
        get.assert_not_called()


def test_fetch_rejects_invalid_response():
    class FakeRequester:
        @staticmethod
        def get(*args, **kwargs):
            return FakeResponse({"ok": False})

    with patch.object(controls.traffic_core, "proxy_preferences", return_value={
        "enabled": True, "url": "https://proxy.example/index.php", "token": "",
    }):
        with pytest.raises(ValueError, match="invalid shared-controls"):
            controls.fetch_global_control_state(FakeRequester)
