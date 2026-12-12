"""Issue #260: a live stack must stay on the field it started on.

Starfront 2026-12-11: an SS Cyg stack was running when a cloud interrupt
slewed the mount to TOI-4137 b. The stack kept adding frames of the new field
and its coadd was exported as SS Cyg with TOI-4137 b's coordinates.
"""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import src.dashboard as dash

SS_CYG = (21.7138, 43.5861)      # RA h, Dec deg
TOI_4137 = (3.3612, 69.0410)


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


class _Mount:
    """A mount that reports a position and whether it is slewing."""

    def __init__(self, ra_h, dec):
        self.pos = (ra_h, dec)
        self.slewing = False

    def ra(self):
        return self.pos[0]

    def dec(self):
        return self.pos[1]

    def is_slewing(self):
        return self.slewing


def _record_goto(ra_h, dec, ts=None):
    with dash._state_lock:
        dash._state["last_commanded_slew"] = {
            "ra": ra_h, "dec": dec, "sky_ra": ra_h, "sky_dec": dec,
            "ts": time.time() if ts is None else ts, "label": "test",
        }


class StackOffTargetTest(unittest.TestCase):
    def setUp(self):
        patches = [
            patch.dict(dash._state["camera"], {"exposing": False}),
            patch.dict(dash._sched_state, {"running": False}),
            patch.dict(dash._stack_state, {"running": False, "cancelled": False}),
            patch.object(dash, "_device_lock", threading.RLock()),
            patch.object(dash, "_preview_commands_allowed", return_value=True),
            patch.object(dash, "_selected_filter_name", return_value=None),
            patch.object(dash, "_stacker", None),
            patch.object(dash, "_stack_preview_b64", None),
            patch.object(dash, "LiveStacker", side_effect=_fake_stacker),
            patch("src.telescope_specs.is_bayer_camera", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with dash._state_lock:
            self._prev_slew = dash._state.get("last_commanded_slew")
        self.addCleanup(self._restore_slew)
        _record_goto(*SS_CYG)

    def _restore_slew(self):
        with dash._state_lock:
            dash._state["last_commanded_slew"] = self._prev_slew

    def _cam(self, on_expose=None):
        cam = MagicMock()
        cam.image_array.return_value = [[0, 1], [1, 0]]
        calls = {"n": 0}

        def expose(*_a, **_k):
            calls["n"] += 1
            if on_expose is not None:
                on_expose(calls["n"])

        cam.expose.side_effect = expose
        return cam

    def test_stack_on_target_runs_to_completion(self):
        mount = _Mount(*SS_CYG)
        with patch.object(dash, "_cam", self._cam()), \
                patch.object(dash, "_tel", mount):
            dash._run_stacking_bg(4, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 4)
        self.assertIsNone(st["error"])
        self.assertIsNone(st["left_target"])
        self.assertAlmostEqual(st["field_ra_h"], SS_CYG[0])

    def test_interrupt_goto_mid_stack_stops_it(self):
        mount = _Mount(*SS_CYG)

        def on_expose(n):
            if n == 3:  # the interrupt's goto lands during frame 3
                _record_goto(*TOI_4137)
                mount.pos = TOI_4137

        with patch.object(dash, "_cam", self._cam(on_expose)), \
                patch.object(dash, "_tel", mount):
            dash._run_stacking_bg(10, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        # Frames 1 and 2 stacked; frame 3 was of the wrong field.
        self.assertEqual(st["frames_stacked"], 2)
        self.assertIn("SS Cyg", st["error"])
        self.assertIn("goto", st["left_target"])
        self.assertFalse(st["running"])

    def test_slewing_mount_stops_the_stack_before_exposing(self):
        mount = _Mount(*SS_CYG)

        def on_expose(n):
            if n == 2:
                mount.slewing = True

        cam = self._cam(on_expose)
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "_tel", mount):
            dash._run_stacking_bg(10, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 1)
        self.assertIn("slewing", st["left_target"])
        self.assertEqual(cam.expose.call_count, 2)

    def test_uncommanded_drift_off_field_stops_the_stack(self):
        mount = _Mount(*SS_CYG)

        def on_expose(n):
            if n == 2:
                mount.pos = (SS_CYG[0], SS_CYG[1] - 5.0)

        with patch.object(dash, "_cam", self._cam(on_expose)), \
                patch.object(dash, "_tel", mount):
            dash._run_stacking_bg(10, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 1)
        self.assertIn("mount reads", st["left_target"])

    def test_small_recentre_goto_on_same_field_does_not_stop(self):
        mount = _Mount(*SS_CYG)

        def on_expose(n):
            if n == 2:
                _record_goto(SS_CYG[0] + 0.001, SS_CYG[1] + 0.05)

        with patch.object(dash, "_cam", self._cam(on_expose)), \
                patch.object(dash, "_tel", mount):
            dash._run_stacking_bg(4, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 4)
        self.assertIsNone(st["left_target"])

    def test_stale_goto_and_mock_mount_do_not_stop_a_stack(self):
        """An old goto elsewhere and a mount that reads a constant position
        (as other tests' mocks do) leave the stack alone: only a change
        during the stack counts."""
        _record_goto(*TOI_4137)
        with patch.object(dash, "_cam", self._cam()), \
                patch.object(dash, "_tel", MagicMock()):
            dash._run_stacking_bg(3, 0.01, 1, export_science=False)
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 3)
        self.assertIsNone(st["left_target"])


    def test_unreadable_mount_position_stops_before_the_first_frame(self):
        mount = MagicMock()
        mount.ra.side_effect = RuntimeError("no RA")
        mount.is_slewing.return_value = False
        cam = self._cam()
        with patch.object(dash, "_cam", cam), \
                patch.object(dash, "_tel", mount), \
                patch.object(dash.time, "sleep"):
            dash._run_stacking_bg(3, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 0)
        cam.expose.assert_not_called()
        self.assertIn("could not be read", st["last_reason"])

    def test_position_read_that_recovers_still_anchors_the_stack(self):
        mount = _Mount(*SS_CYG)
        reads = {"n": 0}
        real_ra = mount.ra

        def flaky_ra():
            reads["n"] += 1
            if reads["n"] == 1:
                raise RuntimeError("busy")
            return real_ra()

        mount.ra = flaky_ra
        with patch.object(dash, "_cam", self._cam()), \
                patch.object(dash, "_tel", mount), \
                patch.object(dash.time, "sleep"):
            dash._run_stacking_bg(2, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 2)
        self.assertIsNone(st["left_target"])

    def test_unverified_centering_goto_gives_the_stack_no_coordinates(self):
        with dash._state_lock:
            dash._state["last_commanded_slew"] = {
                "ra": SS_CYG[0] + 0.01, "dec": SS_CYG[1], "sky_ra": SS_CYG[0],
                "sky_dec": SS_CYG[1], "ts": time.time(), "unverified": True}
        with patch.object(dash, "_cam", self._cam()), \
                patch.object(dash, "_tel", _Mount(*SS_CYG)):
            dash._run_stacking_bg(2, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 2)
        # Neither the unverified goto nor the mount's own reading names it.
        self.assertIsNone(st["field_ra_h"])
        self.assertIsNone(st["field_dec"])

    def test_same_field_nudge_that_is_still_slewing_pauses_the_stack(self):
        mount = _Mount(*SS_CYG)
        polls = {"n": 0}
        real_slewing = mount.is_slewing

        def on_expose(n):
            if n == 2:
                _record_goto(SS_CYG[0] + 0.001, SS_CYG[1] + 0.05)
                mount.slewing = True

        def slewing():
            if mount.slewing:
                polls["n"] += 1
                if polls["n"] >= 3:
                    mount.slewing = False
            return real_slewing()

        mount.is_slewing = slewing
        with patch.object(dash, "_cam", self._cam(on_expose)), \
                patch.object(dash, "_tel", mount), \
                patch.object(dash.time, "sleep"):
            dash._run_stacking_bg(4, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 4)
        self.assertIsNone(st["left_target"])


    def test_old_unverified_centering_goto_still_gives_no_coordinates(self):
        with dash._state_lock:
            dash._state["last_commanded_slew"] = {
                "ra": SS_CYG[0] + 0.01, "dec": SS_CYG[1], "sky_ra": SS_CYG[0],
                "sky_dec": SS_CYG[1], "unverified": True,
                "ts": time.time() - dash._COMMANDED_SLEW_MAX_AGE_S - 60}
        with patch.object(dash, "_cam", self._cam()), \
                patch.object(dash, "_tel", _Mount(*SS_CYG)):
            dash._run_stacking_bg(2, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        self.assertEqual(st["frames_stacked"], 2)
        self.assertIsNone(st["field_ra_h"])
        self.assertIsNone(st["field_dec"])

    def test_slew_after_a_settled_nudge_stops_the_stack(self):
        mount = _Mount(*SS_CYG)

        def on_expose(n):
            if n == 2:
                # A same-field nudge that has already settled by the next check.
                _record_goto(SS_CYG[0] + 0.001, SS_CYG[1] + 0.05)
            if n == 3:
                # Later, an unrelated slew with no new goto (handset, driver).
                mount.slewing = True

        with patch.object(dash, "_cam", self._cam(on_expose)), \
                patch.object(dash, "_tel", mount), \
                patch.object(dash.time, "sleep"):
            dash._run_stacking_bg(6, 0.01, 1, export_science=False,
                                  target_name="SS Cyg")
        st = dict(dash._stack_state)
        # Frame 3 was exposed while the mount moved, so it is dropped.
        self.assertEqual(st["frames_stacked"], 2)
        self.assertIn("slewing", st["left_target"] or "")


class ExportUsesStackFieldTest(unittest.TestCase):
    def test_export_gives_no_coordinates_for_an_unverified_field(self):
        written = {}
        stacker = SimpleNamespace(
            frames_stacked=3, filter_name=None,
            sky_ra_h=None, sky_dec=None, field_unverified=True,
            write_fits=lambda d, f, header_cards=None:
                written.update(header_cards or {}) or True)
        with patch.object(dash, "_fits_export_dir", return_value="/tmp"), \
                patch.object(dash, "_cam", None), \
                patch.object(dash, "_commanded_sky_radec",
                             return_value=TOI_4137), \
                patch.object(dash, "_enqueue_photometry"):
            self.assertTrue(dash._export_live_stack_science(
                stacker, target_name="SS Cyg", enqueue=False))
        self.assertNotIn("RA", written)
        self.assertNotIn("DEC", written)

    def test_export_header_uses_field_recorded_at_stack_start(self):
        written = {}
        enqueued = {}
        stacker = SimpleNamespace(
            frames_stacked=3, filter_name=None,
            sky_ra_h=SS_CYG[0], sky_dec=SS_CYG[1],
            write_fits=lambda d, f, header_cards=None:
                written.update(header_cards or {}) or True)
        with patch.object(dash, "_fits_export_dir", return_value="/tmp"), \
                patch.object(dash, "_cam", None), \
                patch.object(dash, "_commanded_sky_radec",
                             return_value=TOI_4137), \
                patch.object(dash, "_enqueue_photometry",
                             side_effect=lambda path, **k: enqueued.update(k)):
            self.assertTrue(dash._export_live_stack_science(
                stacker, target_name="SS Cyg", enqueue=True))
        self.assertAlmostEqual(written["RA"], round(SS_CYG[0] * 15.0, 6))
        self.assertAlmostEqual(written["DEC"], round(SS_CYG[1], 6))
        self.assertEqual(written["OBJECT"], "SS Cyg")

    def test_export_falls_back_to_commanded_when_stack_has_no_field(self):
        written = {}
        stacker = SimpleNamespace(
            frames_stacked=3, filter_name=None,
            write_fits=lambda d, f, header_cards=None:
                written.update(header_cards or {}) or True)
        with patch.object(dash, "_fits_export_dir", return_value="/tmp"), \
                patch.object(dash, "_cam", None), \
                patch.object(dash, "_commanded_sky_radec",
                             return_value=SS_CYG), \
                patch.object(dash, "_enqueue_photometry"):
            self.assertTrue(dash._export_live_stack_science(
                stacker, target_name="SS Cyg", enqueue=False))
        self.assertAlmostEqual(written["DEC"], round(SS_CYG[1], 6))


if __name__ == "__main__":
    unittest.main()
