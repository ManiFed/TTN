"""Issue #294: a live stack must not sit at 0/N frames with no reason.

Starfront 2026-12-11: a 30 s SS Cyg stack stayed at 0/12 while an autofocus
sweep was stuck holding the camera. The stack thread blocked forever on the
device lock, capture failures were swallowed without touching the status, and
autofocus / horizon scan could start on top of a running stack.
"""

import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash


def _fake_stacker():
    st = MagicMock()
    st.frames_stacked = 0
    st.frames_total = 0
    st.frames_rejected = 0
    st.snr_gain.return_value = 0.0
    st.filter_name = None

    def add_frame(_img):
        st.frames_stacked += 1
        st.frames_total += 1
        return {"reason": "stacked", "frames_stacked": st.frames_stacked,
                "offset": (0.0, 0.0)}

    st.add_frame.side_effect = add_frame
    return st


class StackStallTest(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        patches = [
            patch.dict(dash._state["camera"], {"exposing": False}),
            patch.dict(dash._sched_state, {"running": False}),
            patch.dict(dash._scan_state, {"running": False}),
            patch.dict(dash._focus_state, {"running": False}),
            patch.dict(dash._center_state, {"running": False}),
            patch.dict(dash._stack_state, {"running": False, "cancelled": False}),
            patch.object(dash, "_device_lock", threading.RLock()),
            patch.object(dash, "_preview_commands_allowed", return_value=True),
            patch.object(dash, "_selected_filter_name", return_value=None),
            patch.object(dash, "_stacker", None),
            patch.object(dash, "_stack_preview_b64", None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _cam(self):
        cam = MagicMock()
        cam.image_array.return_value = [[0, 1], [1, 0]]
        return cam

    def test_capture_failures_are_reported_and_stop_the_stack(self):
        cam = self._cam()
        cam.expose.side_effect = RuntimeError("Camera entered error state")
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                patch("src.telescope_specs.is_bayer_camera", return_value=False):
            dash._run_stacking_bg(12, 0.01, 1, export_science=False)
        st = dict(dash._stack_state)
        # Gave up after the consecutive-failure limit, not all 12 frames.
        self.assertEqual(cam.expose.call_count,
                         dash._STACK_MAX_CONSECUTIVE_CAPTURE_FAILURES)
        self.assertEqual(st["frames_failed"],
                         dash._STACK_MAX_CONSECUTIVE_CAPTURE_FAILURES)
        self.assertIn("Camera entered error state", st["last_error"])
        self.assertIn("failed to capture", st["error"])
        self.assertFalse(st["running"])
        self.assertEqual(st["status"], "finished")

    def test_imaging_handoff_keeps_retrying_after_capture_failures(self):
        """The handoff does not watch its stack worker, so it must not die."""
        cam = self._cam()
        n_fail = dash._STACK_MAX_CONSECUTIVE_CAPTURE_FAILURES + 1
        cam.expose.side_effect = [RuntimeError("drop")] * n_fail + [None]
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                patch("src.telescope_specs.is_bayer_camera", return_value=False):
            dash._run_stacking_bg(n_fail + 1, 0.01, 1, export_science=False,
                                  is_science_capture=True)
        st = dict(dash._stack_state)
        self.assertEqual(cam.expose.call_count, n_fail + 1)
        self.assertEqual(st["frames_stacked"], 1)
        self.assertEqual(st["frames_failed"], n_fail)
        self.assertIsNone(st["error"])

    def test_one_failed_capture_does_not_stop_the_stack(self):
        cam = self._cam()
        cam.expose.side_effect = [RuntimeError("blip"), None, None]
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                patch("src.telescope_specs.is_bayer_camera", return_value=False):
            dash._run_stacking_bg(3, 0.01, 1, export_science=False)
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 2)
        self.assertEqual(st["frames_failed"], 1)
        self.assertIsNone(st["error"])
        self.assertEqual(st["last_reason"], "stacked")

    def test_device_lock_is_released_after_each_frame(self):
        cam = self._cam()
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                patch("src.telescope_specs.is_bayer_camera", return_value=False):
            dash._run_stacking_bg(2, 0.01, 1, export_science=False)
            cam.expose.side_effect = RuntimeError("x")
            dash._run_stacking_bg(1, 0.01, 1, export_science=False)
        got = []

        def probe():
            ok = dash._device_lock.acquire(timeout=1)
            got.append(ok)
            if ok:
                dash._device_lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join(2)
        self.assertEqual(got, [True])

    def test_stack_behind_a_held_camera_reports_what_it_waits_on_and_stops(self):
        """The 0/12 case: another run holds the camera and never lets go."""
        holder_ready = threading.Event()
        release = threading.Event()

        def hold():
            with dash._device_lock:
                holder_ready.set()
                release.wait(10)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        holder_ready.wait(2)
        dash._focus_state["running"] = True
        cam = self._cam()
        try:
            with patch.object(dash, "_cam", cam), \
                    patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                    patch.object(dash, "_STACK_DEVICE_WAIT_MIN_S", 1.5), \
                    patch("src.telescope_specs.is_bayer_camera", return_value=False):
                seen = {}
                t = threading.Thread(
                    target=dash._run_stacking_bg, args=(12, -59.9, 1),
                    kwargs={"export_science": False}, daemon=True)
                t.start()
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    with dash._stack_lock:
                        if dash._stack_state.get("status") == "waiting_for_camera":
                            seen = dict(dash._stack_state)
                            break
                    time.sleep(0.05)
                t.join(5)
                self.assertFalse(t.is_alive(), "stack must not hang on the lock")
        finally:
            release.set()
            holder.join(2)
        self.assertEqual(seen.get("waiting_on"), "autofocus")
        st = dict(dash._stack_state)
        cam.expose.assert_not_called()
        self.assertFalse(st["running"])
        self.assertIn("camera stayed busy (autofocus)", st["error"])
        self.assertIsNone(st["waiting_on"])

    def test_stop_lands_while_waiting_for_the_camera(self):
        holder_ready = threading.Event()
        release = threading.Event()

        def hold():
            with dash._device_lock:
                holder_ready.set()
                release.wait(10)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        holder_ready.wait(2)
        cam = self._cam()
        try:
            with patch.object(dash, "_cam", cam), \
                    patch.object(dash, "LiveStacker", side_effect=_fake_stacker), \
                    patch("src.telescope_specs.is_bayer_camera", return_value=False):
                t = threading.Thread(
                    target=dash._run_stacking_bg, args=(12, 30.0, 1),
                    kwargs={"export_science": False}, daemon=True)
                t.start()
                time.sleep(0.3)
                resp = self.client.delete("/api/stack/start")
                self.assertEqual(resp.status_code, 200)
                t.join(3)
                self.assertFalse(t.is_alive(), "stop must land while waiting")
        finally:
            release.set()
            holder.join(2)
        st = dict(dash._stack_state)
        cam.expose.assert_not_called()
        self.assertFalse(st["running"])
        self.assertIsNone(st["error"])

    def test_autofocus_refused_while_stacking(self):
        with patch.object(dash, "_foc", MagicMock()), \
                patch.object(dash, "_cam", MagicMock()):
            dash._stack_state["running"] = True
            resp = self.client.post("/api/focus/auto", json={})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Live stacking", resp.get_json()["error"])

    def test_horizon_scan_refused_while_stacking(self):
        with patch.object(dash, "_tel", MagicMock()), \
                patch.object(dash, "_cam", MagicMock()):
            dash._stack_state["running"] = True
            resp = self.client.post("/api/safety/horizon-scan", json={})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Live stacking", resp.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
