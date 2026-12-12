"""#265: centering status labels units, logs the slew command it sends, and
fails the run when the mount never starts the commanded slew.

Before this, ``node_center_status`` returned ``"commanded_ra": 34.45`` with no
unit, so an operator could not tell hours from degrees, and a run that logged
"Mount never reported Slewing=True" still looked like it had slewed.
"""

from __future__ import annotations

import unittest

from alpaca.platesolve import (
    CenterIteration,
    CenterResult,
    SlewNotStarted,
    center_on_target,
    center_on_target_device,
)
from alpaca.telescope import Telescope


class _FakeTelescope:
    """Minimal ALPACA Telescope stand-in; records the slew it is given."""

    def __init__(self, slew_return):
        self.slew_return = slew_return
        self.calls = []

    def slew_to_coordinates(self, ra_hours, dec_deg):
        self.calls.append((ra_hours, dec_deg))
        return self.slew_return


class _ExposeBoom(Exception):
    pass


class _NoCaptureCamera:
    def expose(self, *args, **kwargs):
        raise _ExposeBoom("camera reached")


class _FakeClient:
    """Answer the few ALPACA reads slew_to_coordinates makes."""

    def __init__(self, started, ra_values, dec_values):
        self.started = started
        self.ra_values = list(ra_values)
        self.dec_values = list(dec_values)
        self.puts = []

    def _get(self, attribute):
        if attribute == "slewing":
            return False
        if attribute == "rightascension":
            return self.ra_values.pop(0)
        if attribute == "declination":
            return self.dec_values.pop(0)
        raise AssertionError(f"unexpected read {attribute}")

    def _put(self, capability, **kwargs):
        self.puts.append((capability, kwargs))

    def wait_for_either(self, predicate, timeout, label):
        return self.started

    def wait_for(self, predicate, timeout, label):
        return True


class CenterStatusUnitsTest(unittest.TestCase):
    def test_result_dict_labels_every_angle(self):
        it = CenterIteration(
            1, 34.450005, 44.305278, 42.52016, 37.72844, 537.232,
            slew_ra_hours=2.296667, slew_dec_deg=44.305278,
        )
        d = CenterResult(
            False, 34.450005, 44.305278, 42.52016, 37.72844, 537.232, [it],
        ).as_dict()

        self.assertEqual(d["target_ra_deg"], 34.45)          # 5-place rounding
        self.assertEqual(d["target_ra_hours"], 2.29667)
        self.assertEqual(d["final_ra_deg"], 42.52016)
        self.assertEqual(d["final_ra_hours"], round(42.52016 / 15.0, 5))

        row = d["iterations"][0]
        for key in (
            "commanded_ra_deg", "commanded_dec_deg",
            "slew_ra_hours", "slew_dec_deg",
            "solved_ra_deg", "solved_dec_deg", "solved_ra_hours",
            "error_arcmin",
        ):
            self.assertIn(key, row, key)
        # The unit-less names are the bug: 34.45 could be hours or degrees.
        for old in ("commanded_ra", "commanded_dec", "solved_ra", "solved_dec",
                    "target_ra", "target_dec", "final_ra", "final_dec"):
            self.assertNotIn(old, row)
            self.assertNotIn(old, d)

    def test_iteration_records_the_slew_command_in_hours(self):
        sent = []

        def slew_fn(ra_hours, dec_deg):
            sent.append((ra_hours, dec_deg))

        result = center_on_target(
            slew_fn,
            lambda: object(),
            lambda image, ra_deg, dec_deg: (34.450005, 44.305278),
            34.450005, 44.305278,
            settle_s=0,
        )

        self.assertTrue(result.success)
        # ALPACA takes RA in hours; the status must show exactly that.
        ra_hours, dec_deg = sent[0]
        self.assertAlmostEqual(ra_hours, 34.450005 / 15.0, places=9)
        self.assertAlmostEqual(dec_deg, 44.305278, places=9)
        it = result.iterations[0]
        self.assertAlmostEqual(it.slew_ra_hours, ra_hours, places=9)
        self.assertAlmostEqual(it.slew_dec_deg, dec_deg, places=9)


class SlewNotStartedTest(unittest.TestCase):
    def test_mount_that_never_slews_fails_the_run(self):
        tel = _FakeTelescope(False)
        with self.assertRaises(SlewNotStarted) as ctx:
            center_on_target_device(
                tel, _NoCaptureCamera(), 34.450005, 44.305278, settle_s=0,
                solver="astap", solver_path="/bin/echo",
            )
        msg = str(ctx.exception)
        self.assertIn("Slewing=True", msg)
        self.assertIn("2.29667 h", msg)          # the command, in hours
        self.assertIn("34.45000", msg)           # and in degrees
        self.assertEqual(len(tel.calls), 1)

    def test_legacy_slew_returning_none_still_captures(self):
        # Injected/duck-typed telescopes return None; that must not be read
        # as "the slew failed".
        tel = _FakeTelescope(None)
        with self.assertRaises(_ExposeBoom):
            center_on_target_device(
                tel, _NoCaptureCamera(), 34.450005, 44.305278, settle_s=0,
                solver="astap", solver_path="/bin/echo",
            )


class TelescopeSlewReturnTest(unittest.TestCase):
    def _telescope(self, started, ra_values, dec_values):
        tel = Telescope("127.0.0.1", 1)
        tel._c = _FakeClient(started, ra_values, dec_values)
        return tel

    def test_returns_false_when_nothing_happened(self):
        tel = self._telescope(False, [1.0, 1.0], [2.0, 2.0])
        self.assertFalse(tel.slew_to_coordinates(2.296667, 44.305278))

    def test_returns_true_when_the_mount_moved_anyway(self):
        # Small slews on an alt-az mount can finish before Slewing is polled.
        tel = self._telescope(False, [1.0, 1.002], [2.0, 2.0])
        self.assertTrue(tel.slew_to_coordinates(2.296667, 44.305278))

    def test_returns_true_when_the_slew_started(self):
        tel = self._telescope(True, [1.0, 2.2], [2.0, 44.3])
        self.assertTrue(tel.slew_to_coordinates(2.296667, 44.305278))


class QuietSlewNearTargetTest(unittest.TestCase):
    def test_records_target_error_for_quiet_slew(self):
        tel = Telescope("127.0.0.1", 1)
        # Mount sits 2.4' from the command and makes no visible adjustment.
        tel._c = _FakeClient(False, [2.296667, 2.296667], [44.265278, 44.265278])
        self.assertFalse(tel.slew_to_coordinates(2.296667, 44.305278))
        self.assertAlmostEqual(tel.last_slew_target_error_arcmin, 2.4, places=2)

    def test_quiet_slew_inside_tolerance_goes_on_to_plate_solve(self):
        tel = _FakeTelescope(False)
        tel.last_slew_target_error_arcmin = 2.4
        with self.assertRaises(_ExposeBoom):
            center_on_target_device(
                tel, _NoCaptureCamera(), 34.450005, 44.305278, settle_s=0,
                tolerance_arcmin=3.0, solver="astap", solver_path="/bin/echo",
            )

    def test_quiet_slew_outside_tolerance_still_fails(self):
        tel = _FakeTelescope(False)
        tel.last_slew_target_error_arcmin = 30.0
        with self.assertRaises(SlewNotStarted):
            center_on_target_device(
                tel, _NoCaptureCamera(), 34.450005, 44.305278, settle_s=0,
                tolerance_arcmin=3.0, solver="astap", solver_path="/bin/echo",
            )


class DashboardCenterStateUnitsTest(unittest.TestCase):
    def test_claim_records_target_in_both_units(self):
        from src import dashboard as dash

        prev = dict(dash._center_state)
        self.addCleanup(lambda: (dash._center_state.clear(),
                                 dash._center_state.update(prev)))
        with dash._center_lock:
            dash._center_state.update({"running": False, "run_id": 0})

        run_id = dash._claim_center_run(34.450005, 44.305278)
        self.assertIsNotNone(run_id)
        with dash._center_lock:
            state = dict(dash._center_state)
            dash._center_state["running"] = False
        self.assertEqual(state["target_ra_deg"], 34.450005)
        self.assertEqual(state["target_dec_deg"], 44.305278)
        self.assertAlmostEqual(state["target_ra_hours"], 34.450005 / 15.0, places=9)


if __name__ == "__main__":
    unittest.main()
