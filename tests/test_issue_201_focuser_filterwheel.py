"""Issue #201: focuser and filter wheel are probed, reported and controllable."""

import threading
import unittest
from unittest.mock import MagicMock, patch

import requests

import src.dashboard as dash


class FocuserFilterWheelTest(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        patches = [
            patch.dict(dash._state["focuser"]),
            patch.dict(dash._state["filterwheel"]),
            patch.dict(dash._state["camera"], {"exposing": False}),
            patch.dict(dash._state, {"server": None, "connected": False}),
            # Other tests can leave these set; start from an idle node.
            patch.dict(dash._sched_state, {"running": False}),
            patch.dict(dash._scan_state, {"running": False}),
            patch.dict(dash._focus_state, {"running": False}),
            patch.dict(dash._stack_state, {"running": False}),
            patch.object(dash, "_science_capture_active", return_value=False),
            patch.object(dash, "_device_lock", threading.RLock()),
            patch.object(dash, "_foc", None),
            patch.object(dash, "_wheel", None),
            patch.object(dash, "_cover", None),
            patch.object(dash, "_cloud", None),
            patch.object(dash, "_manual_disconnect", False),
            patch.object(dash, "_load_config", return_value={"devices": {
                "focuser": {"enabled": False},
                "filterwheel": {"enabled": False}}}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _wheel(self):
        wheel = MagicMock()
        wheel.filter_names.return_value = ["Dark", "IR", "LP"]
        wheel.position.return_value = 0
        return wheel

    def test_connect_ignores_disabled_flag(self):
        with patch.object(dash, "Focuser") as foc, \
                patch.object(dash, "FilterWheel", return_value=self._wheel()):
            foc.return_value.position.return_value = 1200
            dash._do_connect("127.0.0.1", 1)
        status = self.client.get("/api/status").get_json()
        self.assertTrue(status["focuser"]["connected"])
        self.assertEqual(status["focuser"]["position"], 1200)
        self.assertEqual(status["filterwheel"]["name"], "Dark")

    def test_missing_devices_are_reported_as_unsupported(self):
        error = requests.HTTPError("400", response=MagicMock(status_code=400))
        with patch.object(dash, "Focuser") as foc, \
                patch.object(dash, "FilterWheel") as wheel:
            foc.return_value.connect.side_effect = error
            wheel.return_value.connect.side_effect = error
            dash._do_connect("127.0.0.1", 1)
        for key in ("focuser", "filterwheel"):
            self.assertFalse(dash._state[key]["supported"])
            self.assertIn("HTTP 400", dash._state[key]["error"])
        resp = self.client.post("/api/focus/auto", json={})
        self.assertIn("does not offer", resp.get_json()["error"])

    def test_set_filter_by_name(self):
        wheel = self._wheel()
        with patch.object(dash, "_wheel", wheel):
            resp = self.client.post("/api/filter", json={"name": "ir"})
        self.assertEqual(resp.status_code, 200)
        wheel.set_position_by_name.assert_called_once_with("ir")

    def test_new_filter_name_is_published_before_the_lock_is_released(self):
        wheel = self._wheel()
        free_during_reads = []

        def probe():
            def attempt():
                got = dash._device_lock.acquire(blocking=False)
                free_during_reads.append(got)
                if got:
                    dash._device_lock.release()
            other = threading.Thread(target=attempt)
            other.start()
            other.join()
            return 1

        wheel.position.side_effect = probe
        with patch.object(dash, "_wheel", wheel):
            resp = self.client.post("/api/filter", json={"name": "IR"})
        self.assertEqual(resp.status_code, 200)
        # First read is the name check, the second follows the move.
        self.assertEqual(free_during_reads, [True, False])

    def test_stack_records_the_filter_once_it_holds_the_device(self):
        class MoveFinishesWhileWaiting:
            def acquire(self, blocking=True, timeout=-1):
                dash._state["filterwheel"]["name"] = "IR"
                return True

            def release(self):
                pass

            def __enter__(self):
                self.acquire()

            def __exit__(self, *exc):
                return False

        cam = MagicMock()
        cam.expose.side_effect = dash.ExposureCancelled("stop")
        dash._state["filterwheel"]["name"] = "LP"
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "_stacker", None), \
                patch.object(dash, "_device_lock", MoveFinishesWhileWaiting()), \
                patch.object(dash, "_preview_commands_allowed", return_value=True):
            dash._run_stacking_bg(1, 0.1, 1, export_science=False)
            self.assertEqual(dash._stacker.filter_name, "IR")

    def test_live_stack_blocks_filter_change(self):
        wheel = self._wheel()
        with patch.object(dash, "_wheel", wheel), \
                patch.dict(dash._stack_state, {"running": True}):
            resp = self.client.post("/api/filter", json={"name": "IR"})
        self.assertEqual(resp.status_code, 409)
        wheel.set_position_by_name.assert_not_called()

    def test_unknown_name_and_busy_do_not_move(self):
        wheel = self._wheel()
        with patch.object(dash, "_wheel", wheel):
            resp = self.client.post("/api/filter", json={"name": "Ha"})
            self.assertEqual(resp.status_code, 400)
            dash._state["camera"]["exposing"] = True
            resp = self.client.post("/api/filter", json={"name": "IR"})
            self.assertEqual(resp.status_code, 409)
        wheel.set_position_by_name.assert_not_called()


if __name__ == "__main__":
    unittest.main()
