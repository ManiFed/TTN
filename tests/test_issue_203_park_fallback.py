"""Issue #203: Telescope.park() falls back to stopping tracking on ALPACA 1024."""
import unittest
from unittest.mock import MagicMock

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
        self.assertEqual(t.park(), PARK_TRACKING_STOPPED)
        t.set_tracking.assert_called_once_with(False)
        t._c.wait_for.assert_not_called()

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
