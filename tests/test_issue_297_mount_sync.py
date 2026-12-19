#!/usr/bin/env python3
"""Issue #297: an MCP tool to sync the mount to a solved sky position.

Starfront 2026-12-11: the Seestar's own plate solve said RA 37.151 deg /
Dec +44.399 deg while the mount reported RA 34.389 deg / Dec +44.305 deg, and
there was no MCP tool to tell the mount where it really points. node_mount_sync
wraps POST /api/telescope/sync (Alpaca SyncToCoordinates). RA is in HOURS,
like node_slew; every refusal happens before the mount is touched.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash
from alpaca.client import AlpacaError
from alpaca.telescope import Telescope
from src.control_lock import SAFETY_ROUTES
from telescope_mcp.client import AgentClient
from telescope_mcp.local_server import build_server
from tests.test_mcp_guards import call

# Mount readback from the issue (RA 34.389 deg), solved centre (RA 37.151 deg).
MOUNT_RA_H, MOUNT_DEC = 34.389 / 15.0, 44.305
SOLVED_RA_H, SOLVED_DEC = 37.151 / 15.0, 44.399


class MountSyncRouteTest(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        self.tel = MagicMock(spec=Telescope)
        self.tel._c = MagicMock()
        self.tel._c._get.return_value = False
        self.tel.ra.return_value = MOUNT_RA_H
        self.tel.dec.return_value = MOUNT_DEC
        self._patches = [
            patch.object(dash, "_tel", self.tel),
            patch.object(dash, "_science_capture_active", return_value=False),
            patch.object(dash, "_stand_down_latched", return_value=False),
            patch.object(dash, "_slew_rejection", return_value=None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _post(self, **body):
        body.setdefault("confirm", True)
        return self.client.post("/api/telescope/sync", json=body)

    def test_success_syncs_in_hours_and_reports_offset(self):
        self.tel.ra.side_effect = [MOUNT_RA_H, SOLVED_RA_H]
        self.tel.dec.side_effect = [MOUNT_DEC, SOLVED_DEC]
        r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.tel.sync_to_coordinates.assert_called_once_with(SOLVED_RA_H, SOLVED_DEC)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["synced_ra_hours"], SOLVED_RA_H)
        self.assertAlmostEqual(body["mount_before"]["ra_hours"], MOUNT_RA_H)
        self.assertAlmostEqual(body["mount_after"]["ra_hours"], SOLVED_RA_H)
        self.assertAlmostEqual(body["offset_deg"], 2.0, delta=0.1)
        self.tel.begin_slew.assert_not_called()

    def test_sync_forgets_the_recorded_goto(self):
        with dash._state_lock:
            dash._state["last_commanded_slew"] = {"ra": 1.0, "dec": 2.0, "ts": 1.0}
        try:
            self.assertEqual(self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC).status_code, 200)
            self.assertIsNone(dash._state.get("last_commanded_slew"))
        finally:
            with dash._state_lock:
                dash._state["last_commanded_slew"] = None

    def test_telescope_not_connected(self):
        with patch.object(dash, "_tel", None):
            self.assertEqual(self._post(ra=1.0, dec=1.0).status_code, 400)

    def test_requires_confirm(self):
        for body in ({"ra": SOLVED_RA_H, "dec": SOLVED_DEC},
                     {"ra": SOLVED_RA_H, "dec": SOLVED_DEC, "confirm": "yes"},
                     {"ra": SOLVED_RA_H, "dec": SOLVED_DEC, "confirm": False}):
            r = self.client.post("/api/telescope/sync", json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertTrue(r.get_json()["confirm_required"])
        self.tel.sync_to_coordinates.assert_not_called()

    def test_invalid_coordinates_never_reach_the_mount(self):
        bad = [
            {"ra": 37.151 / 15.0 + 24.0, "dec": 44.0},   # RA >= 24
            {"ra": 24.0, "dec": 44.0},
            {"ra": -0.1, "dec": 44.0},
            {"ra": 2.0, "dec": 90.5},
            {"ra": 2.0, "dec": -91.0},
            {"ra": float("nan"), "dec": 44.0},
            {"ra": 2.0, "dec": float("inf")},
            {"ra": "2.4", "dec": 44.0},
            {"ra": True, "dec": 44.0},
            {"ra": 2.4},
            {"dec": 44.0},
        ]
        bad.append({"ra": 10 ** 400, "dec": 0.0})   # OverflowError in float()
        for body in bad:
            with self.subTest(body=body):
                r = self._post(**body)
                self.assertEqual(r.status_code, 400)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_non_object_body_rejected(self):
        r = self.client.post("/api/telescope/sync", json=[1, 2])
        self.assertEqual(r.status_code, 400)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_unsafe_state_or_horizon_rejects(self):
        with patch.object(dash, "_slew_rejection",
                          return_value="system is in an unsafe state (rain)"):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 403)
        self.assertIn("unsafe", r.get_json()["error"])
        self.tel.sync_to_coordinates.assert_not_called()

    def test_safety_trip_while_waiting_for_device_lock_rejects(self):
        calls = iter([None, "system is in an unsafe state (rain)"])
        with patch.object(dash, "_slew_rejection",
                          side_effect=lambda *a: next(calls)):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 403)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_science_capture_blocks(self):
        with patch.object(dash, "_science_capture_active", return_value=True):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_stand_down_blocks(self):
        with patch.object(dash, "_stand_down_latched", return_value=True):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.get_json()["stood_down"])
        self.tel.sync_to_coordinates.assert_not_called()

    def test_slewing_mount_blocks(self):
        self.tel._c._get.return_value = True
        r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.get_json()["retryable"])
        self.tel.sync_to_coordinates.assert_not_called()

    def test_unreadable_or_unknown_motion_state_fails_closed(self):
        # None is what a null Alpaca Value reads as; Telescope.is_slewing()
        # would coerce it to False, so the route must read the raw value.
        for value in (RuntimeError("boom"), None, "false"):
            with self.subTest(value=value):
                self.tel.sync_to_coordinates.reset_mock()
                if isinstance(value, Exception):
                    self.tel._c._get.side_effect = value
                else:
                    self.tel._c._get.side_effect = None
                    self.tel._c._get.return_value = value
                r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
                self.assertEqual(r.status_code, 502)
                self.tel.sync_to_coordinates.assert_not_called()

    def test_out_of_range_mount_readback_fails_closed(self):
        for ra, dec in ((2.0, 360.0), (30.0, 0.0), (-1.0, 0.0), (2.0, -91.0)):
            with self.subTest(ra=ra, dec=dec):
                self.tel.ra.return_value, self.tel.dec.return_value = ra, dec
                r = self._post(ra=2.0, dec=0.0)
                self.assertEqual(r.status_code, 502)
                self.tel.sync_to_coordinates.assert_not_called()

    def test_stand_down_latched_while_waiting_for_device_lock(self):
        # Latch appears after the early check but before the sync acts.
        calls = iter([False, True])
        with patch.object(dash, "_stand_down_latched",
                          side_effect=lambda: next(calls)):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.get_json()["stood_down"])
        self.tel.sync_to_coordinates.assert_not_called()

    def test_centering_run_blocks(self):
        with patch.dict(dash._center_state, {"running": True}):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_exposure_reserved_under_the_lock_blocks(self):
        # An exposure that reserved the camera after the early check but before
        # the sync took the lock must still refuse the sync.
        calls = iter([False, True])
        with patch.object(dash, "_science_capture_active",
                          side_effect=lambda: next(calls)):
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 409)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_goto_record_is_cleared_before_the_driver_call(self):
        # If the mount applies the sync but the reply is lost, the stale goto
        # must already be gone.
        with dash._state_lock:
            dash._state["last_commanded_slew"] = {"ra": 1.0, "dec": 2.0, "ts": 1.0}

        def lost_reply(*_a):
            self.assertIsNone(dash._state.get("last_commanded_slew"))
            raise AlpacaError("timed out", code=1279)

        self.tel.sync_to_coordinates.side_effect = lost_reply
        try:
            r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
            self.assertEqual(r.status_code, 502)
            self.assertIsNone(dash._state.get("last_commanded_slew"))
        finally:
            with dash._state_lock:
                dash._state["last_commanded_slew"] = None

    def test_far_from_mount_readback_is_refused(self):
        # A solve in degrees passed as hours, or a wrong field: ~9 deg is fine
        # for a sync, but 40 deg is not.
        r = self._post(ra=SOLVED_RA_H + 3.0, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 422)
        self.assertGreater(r.get_json()["offset_deg"], dash.MAX_MOUNT_SYNC_OFFSET_DEG)
        self.tel.sync_to_coordinates.assert_not_called()

    def test_unreadable_mount_position_fails_closed(self):
        self.tel.ra.side_effect = RuntimeError("boom /Users/x/secret")
        r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("secret", r.get_data(as_text=True))
        self.tel.sync_to_coordinates.assert_not_called()

    def test_driver_refusal_is_reported_without_exception_text(self):
        self.tel.sync_to_coordinates.side_effect = AlpacaError(
            "SET_SCOPE_SYNC fail /Users/x/secret", code=1279)
        r = self._post(ra=SOLVED_RA_H, dec=SOLVED_DEC)
        self.assertEqual(r.status_code, 502)
        self.assertTrue(r.get_json()["driver_refused"])
        self.assertNotIn("secret", r.get_data(as_text=True))

    def test_large_offset_needs_the_override(self):
        far_dec = SOLVED_DEC - 50.0
        r = self._post(ra=SOLVED_RA_H, dec=far_dec)
        self.assertEqual(r.status_code, 422)
        self.tel.sync_to_coordinates.assert_not_called()
        r = self._post(ra=SOLVED_RA_H, dec=far_dec, allow_large_offset=True)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertTrue(r.get_json()["large_offset"])
        self.tel.sync_to_coordinates.assert_called_once_with(SOLVED_RA_H, far_dec)

    def test_separation_helper(self):
        self.assertAlmostEqual(dash._sky_separation_deg(0, 0, 6, 0), 90.0, places=6)
        self.assertAlmostEqual(dash._sky_separation_deg(3, 10, 3, 10), 0.0, places=6)
        # RA wraps at 24 h.
        self.assertAlmostEqual(dash._sky_separation_deg(23.9, 0, 0.1, 0), 3.0, places=6)

    def test_sync_is_not_a_never_refused_safety_route(self):
        self.assertNotIn(("POST", "/api/telescope/sync"), SAFETY_ROUTES)


class MountSyncMcpToolTest(unittest.TestCase):
    def setUp(self):
        self.agent = MagicMock(spec=AgentClient)
        self.agent.post.return_value = {"ok": True}
        self.server = build_server(self.agent, with_cloud=False)

    def test_routes_hours_and_confirm_to_the_node(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"}, clear=True):
            ok, text = call(self.server, "node_mount_sync",
                            {"ra_hours": SOLVED_RA_H, "dec_deg": SOLVED_DEC,
                             "confirm": True})
        self.assertTrue(ok, text)
        path, body = self.agent.post.call_args.args[:2]
        self.assertEqual(path, "/api/telescope/sync")
        self.assertEqual(body, {"ra": SOLVED_RA_H, "dec": SOLVED_DEC, "confirm": True})

    def test_large_offset_override_reaches_the_node(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"}, clear=True):
            ok, text = call(self.server, "node_mount_sync",
                            {"ra_hours": SOLVED_RA_H, "dec_deg": SOLVED_DEC,
                             "confirm": True, "allow_large_offset": True})
        self.assertTrue(ok, text)
        self.assertIs(self.agent.post.call_args.args[1]["allow_large_offset"], True)

    def test_requires_confirm(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"}, clear=True):
            ok, text = call(self.server, "node_mount_sync",
                            {"ra_hours": SOLVED_RA_H, "dec_deg": SOLVED_DEC})
        self.assertFalse(ok)
        self.assertIn("confirm", text)
        self.agent.post.assert_not_called()

    def test_refuses_production(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "production"}, clear=True):
            ok, text = call(self.server, "node_mount_sync",
                            {"ra_hours": SOLVED_RA_H, "dec_deg": SOLVED_DEC,
                             "confirm": True})
        self.assertFalse(ok)
        self.assertIn("production", text)
        self.agent.post.assert_not_called()

    def test_invalid_coordinates_refused_before_the_node(self):
        bad = [{"ra_hours": 37.151, "dec_deg": 44.4},    # degrees passed as hours
               {"ra_hours": 24.0, "dec_deg": 0.0},
               {"ra_hours": -1.0, "dec_deg": 0.0},
               {"ra_hours": 2.0, "dec_deg": 91.0},
               {"ra_hours": 2.0, "dec_deg": -90.5},
               {"ra_hours": float("nan"), "dec_deg": 0.0},
               {"ra_hours": 2.0, "dec_deg": float("inf")}]
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"}, clear=True):
            for args in bad:
                with self.subTest(args=args):
                    ok, _ = call(self.server, "node_mount_sync",
                                 {**args, "confirm": True})
                    self.assertFalse(ok)
        self.agent.post.assert_not_called()

    def test_docstring_states_ra_is_hours(self):
        import asyncio
        tools = asyncio.run(self.server.list_tools())
        tool = next(t for t in tools if t.name == "node_mount_sync")
        self.assertIn("HOURS", tool.description)


class TelescopeSyncUnitTest(unittest.TestCase):
    def test_driver_sync_sends_hours_and_degrees(self):
        tel = Telescope.__new__(Telescope)
        tel._c = MagicMock()
        tel.sync_to_coordinates(2.4767, 44.399)
        args, kwargs = tel._c._put.call_args
        self.assertEqual(args[0], "synctocoordinates")
        self.assertEqual(kwargs["RightAscension"], 2.4767)
        self.assertEqual(kwargs["Declination"], 44.399)


if __name__ == "__main__":
    unittest.main()

