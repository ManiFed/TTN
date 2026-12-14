"""Issue #203: Telescope.park() falls back to stopping tracking on ALPACA 1024."""
import unittest
from unittest.mock import MagicMock, patch

from alpaca.client import AlpacaError, NOT_IMPLEMENTED
from alpaca.telescope import Telescope, PARK_PARKED, PARK_TRACKING_STOPPED


def _tel():
    t = Telescope.__new__(Telescope)
    t._c = MagicMock()
    t.is_parked = MagicMock(return_value=True)
    t.set_tracking = MagicMock()
    return t


def _err(code):
    e = AlpacaError.__new__(AlpacaError)
    Exception.__init__(e, f"err {code}")
    e.code = code
    return e


class ParkFallbackTests(unittest.TestCase):
    def test_park_supported(self):
        t = _tel()
        self.assertEqual(t.park(), PARK_PARKED)
        t.set_tracking.assert_not_called()

    def test_not_implemented_stops_tracking(self):
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        # First read still tracking, then the mount confirms it stopped.
        t._c._get.side_effect = [True, False]
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_TRACKING_STOPPED)
        t.set_tracking.assert_called_once_with(False)
        self.assertEqual(t._c._get.call_count, 2)
        for call in t._c._get.call_args_list:
            self.assertEqual(call.args[0], "tracking")
            # Each read is bounded by the remaining verification budget.
            self.assertLessEqual(call.kwargs["timeout"], 2.0)
            self.assertGreater(call.kwargs["timeout"], 0)
        t._c.wait_for.assert_not_called()

    def test_not_implemented_rejects_non_boolean_tracking_value(self):
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        # null/missing-like and string values must not confirm.
        t._c._get.side_effect = [None, "false", True, False]
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_TRACKING_STOPPED)
        self.assertEqual(t._c._get.call_count, 4)

    def test_tracking_still_on_times_out(self):
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        t._c._get.return_value = True
        clock = iter(i * 0.5 for i in range(1000))
        with patch("alpaca.telescope.time.sleep"), \
                patch("alpaca.telescope.time.monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(TimeoutError):
                t.park()

    def test_late_false_reading_is_not_accepted(self):
        """A False that arrives after the deadline does not confirm."""
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        times = iter([0.0, 0.0, 6.0])  # deadline set, budget check, read returns late
        t._c._get.return_value = False
        with patch("alpaca.telescope.time.sleep"), \
                patch("alpaca.telescope.time.monotonic", side_effect=lambda: next(times, 6.0)):
            with self.assertRaises(TimeoutError):
                t.park()

    def test_read_errors_are_retried_within_budget(self):
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        t._c._get.side_effect = [OSError("timeout"), False]
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_TRACKING_STOPPED)

    def test_other_error_propagates(self):
        t = _tel()
        t._c._put.side_effect = _err(1035)
        with self.assertRaises(AlpacaError):
            t.park()
        t.set_tracking.assert_not_called()

    def test_fallback_failure_raises(self):
        t = _tel()
        t._c._put.side_effect = _err(NOT_IMPLEMENTED)
        t.set_tracking.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            t.park()


if __name__ == "__main__":
    unittest.main()
