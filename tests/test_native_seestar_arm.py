"""Arm open/close through the telescope's ALPACA Unpark/Park on a Seestar."""

import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash
from alpaca.client import AlpacaError


class SeestarArmRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        self.tel = MagicMock()
        self.tel.park.return_value = "parked"
        patches = [
            patch.dict(dash._state["cover"]),
            patch.dict(dash._state["telescope"]),
            patch.dict(dash._state, {"server": None, "connected": False}),
            patch.object(dash, "_cover", None),
            patch.object(dash, "_seestar_arm", self.tel),
            patch.object(dash, "_cloud", None),
            patch.object(dash, "_load_config", return_value={
                "devices": {"covercalibrator": {"enabled": True}}}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_open_unparks_the_telescope(self):
        resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(),
                         {"ok": True, "started": True, "arm_state": 3})
        self.tel.unpark.assert_called_once_with()
        self.tel.park.assert_not_called()
        self.assertFalse(dash._state["telescope"]["arm_busy"])
        self.assertEqual(dash._state["telescope"]["arm_state"], 3)

    def test_close_parks_the_telescope(self):
        resp = self.client.post("/api/arm/close")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(),
                         {"ok": True, "started": True, "arm_state": 1})
        self.tel.park.assert_called_once_with()
        self.tel.unpark.assert_not_called()

    def test_close_reports_when_park_only_stopped_tracking(self):
        self.tel.park.return_value = "tracking_stopped"
        self.tel.last_park_detail = "native Seestar park failed: auth required"
        resp = self.client.post("/api/arm/close")
        self.assertEqual(resp.status_code, 502)
        body = resp.get_json()
        self.assertIn("auth required", body["error"])
        self.assertNotIn("ok", body)
        self.assertIsNone(dash._state["telescope"]["arm_state"])
        self.assertFalse(dash._state["telescope"]["arm_busy"])

    def test_open_failure_is_reported_and_state_is_unknown(self):
        self.tel.unpark.side_effect = AlpacaError("nope", code=1024)
        resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 502)
        body = resp.get_json()
        self.assertIn("Arm open failed", body["error"])
        self.assertNotIn("ok", body)
        self.assertFalse(dash._state["telescope"]["arm_busy"])
        self.assertIsNone(dash._state["telescope"]["arm_state"])

    def test_without_cover_or_seestar_the_old_error_stays(self):
        with patch.object(dash, "_seestar_arm", None):
            dash._state["cover"]["error"] = "no cover device"
            resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no cover device", resp.get_json()["error"])


class SeestarArmConnectTests(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        self.tel = MagicMock()
        patches = [
            patch.dict(dash._state["cover"]),
            patch.dict(dash._state["telescope"]),
            patch.dict(dash._state, {"server": None, "connected": False}),
            patch.object(dash, "_tel", None),
            patch.object(dash, "_cam", None),
            patch.object(dash, "_foc", None),
            patch.object(dash, "_wheel", None),
            patch.object(dash, "_cover", None),
            patch.object(dash, "_seestar_arm", None),
            patch.object(dash, "_cloud", None),
            patch.object(dash, "_safety_mgr", None),
            patch.object(dash, "_manual_disconnect", False),
            patch.object(dash, "_sync_mount_site_time"),
            patch.object(dash, "_connect_optional", return_value=None),
            patch.object(dash, "_attach_seestar_native_park", return_value=False),
            patch.object(dash, "_load_config", return_value={
                "alpaca": {"api_version": 1},
                "devices": {
                    "telescope": {"enabled": True, "device_number": 0},
                    "covercalibrator": {"enabled": True, "device_number": 0},
                }}),
            patch.object(dash, "Telescope", return_value=self.tel),
            patch("alpaca.discovery._fetch_device_info",
                  return_value={"device_name": "Seestar S50", "serial": ""}),
            patch("src.config_patch.apply_config_patch"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.cover_cls = MagicMock()
        self.cover_cls.return_value.connect.side_effect = RuntimeError("no cover")
        p = patch.object(dash, "CoverCalibrator", self.cover_cls)
        p.start()
        self.addCleanup(p.stop)

    def test_seestar_without_cover_routes_arm_through_telescope(self):
        dash._do_connect("127.0.0.1", 1)
        self.assertIs(dash._seestar_arm, self.tel)
        self.assertIsNone(dash._state["cover"]["error"])
        self.assertIsNone(dash._state["telescope"]["arm_state"])
        self.assertEqual(dash._state["telescope"]["arm_control"], "telescope")
        resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 200)
        self.tel.unpark.assert_called_once_with()

    def test_non_seestar_without_cover_keeps_not_supported(self):
        with patch("alpaca.discovery._fetch_device_info",
                   return_value={"device_name": "Telescope Simulator",
                                 "serial": ""}):
            dash._do_connect("127.0.0.1", 1)
        self.assertIsNone(dash._seestar_arm)
        self.assertIsNone(dash._state["telescope"]["arm_control"])
        resp = self.client.post("/api/arm/open")
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
