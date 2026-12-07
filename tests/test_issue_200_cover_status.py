"""Issue #200: cover connect/open/close failures must be visible to callers."""

import unittest
from unittest.mock import MagicMock, patch

import requests

import src.dashboard as dash
from alpaca.client import AlpacaError


def _http_error(status):
    response = MagicMock(status_code=status)
    return requests.HTTPError(f"{status} Client Error", response=response)


class CoverStatusTest(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        patches = [
            patch.dict(dash._state["cover"]),
            patch.dict(dash._state["telescope"]),
            patch.dict(dash._state, {"server": None, "connected": False}),
            patch.object(dash, "_cover", None),
            patch.object(dash, "_cloud", None),
            patch.object(dash, "_manual_disconnect", False),
            patch.object(dash, "_load_config", return_value={
                "devices": {"covercalibrator": {"enabled": True}}}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _connect(self, exc):
        with patch.object(dash, "CoverCalibrator") as cls:
            cls.return_value.connect.side_effect = exc
            dash._do_connect("127.0.0.1", 1)

    def test_missing_cover_is_reported_as_not_supported(self):
        self._connect(_http_error(400))
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["telescope"]["arm_state"], "not supported")
        self.assertTrue(status["cover"]["enabled"])
        self.assertFalse(status["cover"]["connected"])
        self.assertIn("HTTP 400", status["cover"]["error"])
        # A telescope poll must not turn it back into null.
        self.assertEqual(dash._read_arm_state(), "not supported")
        for action in ("open", "close"):
            resp = self.client.post(f"/api/arm/{action}")
            self.assertEqual(resp.status_code, 400)
            self.assertIn("does not support", resp.get_json()["error"])

    def test_other_connect_failure_is_not_called_unsupported(self):
        self._connect(requests.ConnectionError("refused"))
        self.assertIsNone(dash._state["telescope"]["arm_state"])
        self.assertIn("Could not connect", dash._state["cover"]["error"])

    def test_failed_command_is_not_ok(self):
        cover = MagicMock()
        cover.open_cover.side_effect = AlpacaError("nope", code=1279)
        with patch.object(dash, "_cover", cover):
            resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 502)
        self.assertNotIn("ok", resp.get_json())
        self.assertIn("1279", resp.get_json()["error"])
        self.assertFalse(dash._state["telescope"]["arm_busy"])

    def test_accepted_command_returns_arm_state(self):
        cover = MagicMock()
        cover.cover_state.return_value = 2
        with patch.object(dash, "_cover", cover):
            resp = self.client.post("/api/arm/close")
        self.assertEqual(resp.get_json(),
                         {"ok": True, "started": True, "arm_state": 2})
        cover.close_cover.assert_called_once_with()

    def test_state_read_failure_is_recorded(self):
        cover = MagicMock()
        cover.cover_state.side_effect = _http_error(500)
        with patch.object(dash, "_cover", cover):
            self.assertIsNone(dash._read_arm_state())
        self.assertIn("HTTP 500", dash._state["cover"]["error"])


if __name__ == "__main__":
    unittest.main()
