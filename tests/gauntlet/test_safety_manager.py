"""Gauntlet: SafetyManager vs. dying hardware and dawn (F5, F12 adjacent).

The watchdog must park on prolonged disconnect, park at dawn, recover the
latch at dusk, and never double-park.  Exercised synchronously by calling
the check methods the monitor thread runs, with a programmable telescope.
"""

import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from alpaca.safety_manager import SafetyManager, sun_is_rising


class FakeTelescope:
    """Programmable ALPACA telescope double."""

    def __init__(self):
        self.reachable = True
        self.reconnectable = False
        self.park_calls = 0
        self.park_raises = False
        # Mirrors Telescope.park(): "parked", or "tracking_stopped" when the
        # driver has no Park (Seestar).
        self.park_result = "parked"
        # Mirrors ALPACA Connected: HTTP can succeed while Value=false.
        self.device_connected = True
        self._c = self  # SafetyManager pings via tel._c.ping()

    # AlpacaClient surface
    def ping(self, timeout=5.0):
        if not self.reachable:
            raise ConnectionError("telescope unreachable")
        return bool(self.device_connected)

    def connect(self):
        if not self.reconnectable:
            raise ConnectionError("still unreachable")
        self.reachable = True
        self.device_connected = True

    def disconnect(self):
        self.device_connected = False

    def park(self):
        if self.park_raises:
            raise RuntimeError("park command failed")
        self.park_calls += 1
        return self.park_result


def _mgr(tel, **safety_over) -> SafetyManager:
    safety = {
        "enabled": True,
        "disconnect_timeout": 0.05,
        "heartbeat_interval": 0.01,
        "heartbeat_timeout": 0.1,
        "reconnect_attempts": 1,
        "reconnect_delay": 0.0,
        "park_at_dawn": True,
        "observer": {"latitude": 31.36, "longitude": -99.44},
    }
    safety.update(safety_over)
    mgr = SafetyManager(config={"safety": safety})
    mgr.attach_telescope(tel)
    # Skip the 10 s post-attach grace period.
    mgr._telescope_attached_at = time.monotonic() - 60
    return mgr


class DisconnectParkTest(unittest.TestCase):
    def test_healthy_telescope_stays_safe(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr._run_connection_check()
        self.assertTrue(mgr.is_safe())
        self.assertEqual(tel.park_calls, 0)

    def test_transient_dropout_recovers_via_reconnect(self):
        tel = FakeTelescope()
        tel.reachable = False
        tel.reconnectable = True
        mgr = _mgr(tel)
        mgr._run_connection_check()
        self.assertTrue(mgr.is_safe())        # reconnect succeeded
        self.assertEqual(tel.park_calls, 0)

    def test_prolonged_disconnect_parks(self):
        tel = FakeTelescope()
        tel.reachable = False
        mgr = _mgr(tel)
        mgr._run_connection_check()            # starts the disconnect timer
        self.assertTrue(mgr.is_safe())         # within timeout — still safe
        time.sleep(0.08)                       # exceed disconnect_timeout
        mgr._run_connection_check()
        self.assertFalse(mgr.is_safe())
        # The scope was unreachable, so park is attempted but state is latched
        # regardless — the crucial part is the latch + reason.
        self.assertIn("unreachable", mgr.status()["reason"])

    def test_park_failure_still_latches_unsafe(self):
        tel = FakeTelescope()
        tel.park_raises = True
        mgr = _mgr(tel)
        mgr.emergency_park("test failure")
        status = mgr.status()
        self.assertFalse(status["safe"])
        self.assertTrue(status["park_attempted"])   # latched: no retry storm
        self.assertFalse(status["parked"])           # but the mount never parked
        self.assertEqual(status["park_state"], "failed")

    def test_parked_false_when_driver_only_stopped_tracking(self):
        """#273: a Seestar cannot Park, so safety must not claim it did."""
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        status = mgr.status()
        self.assertFalse(status["safe"])
        self.assertFalse(status["parked"])           # agrees with the mount
        self.assertTrue(status["park_attempted"])
        self.assertEqual(status["park_state"], "tracking_stopped")

    def test_parked_true_when_mount_really_parks(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening)")
        status = mgr.status()
        self.assertTrue(status["parked"])
        self.assertEqual(status["park_state"], "parked")

    def test_failed_park_can_be_retried_after_dusk_clear(self):
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening)")
        with patch("alpaca.safety_manager._solar_elevation", return_value=-25.0):
            mgr._run_dawn_clear()
        self.assertTrue(mgr.is_safe())
        # A new stop on the next evening must park again, not be swallowed by
        # the previous attempt latch.
        mgr.emergency_park("twilight (evening)")
        self.assertEqual(tel.park_calls, 2)
    def test_emergency_park_is_idempotent(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("first")
        mgr.emergency_park("second")
        self.assertEqual(tel.park_calls, 1)
        self.assertIn("first", mgr.status()["reason"])

    def test_on_unsafe_callback_failure_does_not_block_park(self):
        tel = FakeTelescope()
        mgr = SafetyManager(config={"safety": {"observer": {}}},
                            on_unsafe=lambda: 1 / 0)
        mgr.attach_telescope(tel)
        mgr.emergency_park("with exploding callback")
        self.assertEqual(tel.park_calls, 1)

    def test_reattach_clears_latched_state(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("oops")
        self.assertFalse(mgr.is_safe())
        mgr.attach_telescope(tel)
        self.assertTrue(mgr.is_safe())

    def test_live_heartbeat_clears_stale_unreachable_latch(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        self.assertFalse(mgr.is_safe())
        # emergency_park disconnects; restore Connected=true to model a live
        # device that already reports connected without needing reconnect.
        tel.device_connected = True

        mgr._run_connection_check()

        status = mgr.status()
        self.assertTrue(status["safe"])
        self.assertFalse(status["parked"])
        self.assertEqual(status["reason"], "")
        self.assertTrue(status["heartbeat_ok"])

    def test_heartbeat_connected_false_keeps_unreachable_latch(self):
        """HTTP-ok ping with Value=false must not clear the latch (Codex #75)."""
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        self.assertFalse(tel.device_connected)
        tel.reachable = True
        tel.reconnectable = False

        mgr._run_connection_check()

        self.assertFalse(mgr.is_safe())
        self.assertIn("unreachable", mgr.status()["reason"])
        self.assertFalse(mgr.status()["heartbeat_ok"])

    def test_reconnect_after_connected_false_clears_unreachable_latch(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        self.assertFalse(tel.device_connected)
        tel.reconnectable = True

        mgr._run_connection_check()

        status = mgr.status()
        self.assertTrue(status["safe"])
        self.assertTrue(tel.device_connected)
        self.assertEqual(status["reason"], "")

    def test_stop_after_heartbeat_recovery_parks_again(self):
        """Review #279: recovery must rearm the park latch for the next stop."""
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        tel.device_connected = True
        mgr._run_connection_check()          # heartbeat recovery clears the stop
        self.assertTrue(mgr.is_safe())
        self.assertFalse(mgr.status()["park_attempted"])

        with patch("alpaca.safety_manager._solar_elevation", return_value=+5.0):
            mgr._run_dawn_check()            # next stop must not be swallowed

        self.assertFalse(mgr.is_safe())
        self.assertEqual(tel.park_calls, 2)
        self.assertTrue(mgr.status()["park_attempted"])

    def test_stop_after_reconnect_recovery_parks_again(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        tel.reachable = False
        tel.reconnectable = True
        mgr._run_connection_check()          # reconnect recovery clears the stop
        self.assertTrue(mgr.is_safe())
        self.assertFalse(mgr.status()["park_attempted"])

        mgr.emergency_park("high wind")      # next stop must not be swallowed

        self.assertFalse(mgr.is_safe())
        self.assertEqual(tel.park_calls, 2)
        self.assertIn("high wind", mgr.status()["reason"])

    def test_live_heartbeat_does_not_clear_other_safety_latches(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("high wind")
        tel.device_connected = True  # live heartbeat ok must not clear non-unreachable

        mgr._run_connection_check()

        self.assertFalse(mgr.is_safe())
        self.assertEqual(mgr.status()["reason"], "high wind")


class DawnParkTest(unittest.TestCase):
    def test_sun_above_threshold_parks(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=+5.0), \
                patch("alpaca.safety_manager.sun_is_rising", return_value=True):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        self.assertTrue(mgr.status()["reason"].startswith("dawn"))
        self.assertEqual(tel.park_calls, 1)

    def test_evening_label_when_sun_is_falling(self):
        """#273: an evening stop must read "twilight (evening)", not "dawn"."""
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-4.2), \
                patch("alpaca.safety_manager.sun_is_rising", return_value=False):
            mgr._run_dawn_check()
        reason = mgr.status()["reason"]
        self.assertFalse(mgr.is_safe())
        self.assertTrue(reason.startswith("twilight (evening)"), reason)
        self.assertIn("-4.2", reason)
        self.assertEqual(tel.park_calls, 1)

    def test_evening_label_still_autoclears_at_dusk(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-4.2), \
                patch("alpaca.safety_manager.sun_is_rising", return_value=False):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        with patch("alpaca.safety_manager._solar_elevation", return_value=-6.75):
            mgr._run_dawn_clear()
        self.assertTrue(mgr.is_safe())
        self.assertEqual(mgr.status()["reason"], "")

    def test_sun_is_rising_tracks_the_real_sun(self):
        """Real NOAA math: descending in the evening, climbing in the morning."""
        austin = (30.27, -97.74)
        evening = datetime(2026, 12, 11, 0, 30, tzinfo=timezone.utc).timestamp()
        morning = datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc).timestamp()
        self.assertFalse(sun_is_rising(*austin, utc_unix=evening))
        self.assertTrue(sun_is_rising(*austin, utc_unix=morning))

    def test_dawn_latch_autoclears_at_dusk(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=+5.0):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        with patch("alpaca.safety_manager._solar_elevation", return_value=-25.0):
            mgr._run_dawn_clear()
        self.assertTrue(mgr.is_safe())

    def test_dusk_clear_leaves_non_dawn_latch_alone(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 600s")
        with patch("alpaca.safety_manager._solar_elevation", return_value=-25.0):
            mgr._run_dawn_clear()
        self.assertFalse(mgr.is_safe())  # disconnect park must not auto-clear

    def test_no_location_never_dawn_parks(self):
        tel = FakeTelescope()
        mgr = _mgr(tel, observer={})
        with patch("alpaca.safety_manager._solar_elevation", return_value=+30.0):
            mgr._run_dawn_check()
        self.assertTrue(mgr.is_safe())


class TwilightBrightOnlyTest(unittest.TestCase):
    def test_astronomical_dark_allows_any_target(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-20.0):
            mgr._run_dawn_check()
        self.assertTrue(mgr.is_safe())
        self.assertFalse(mgr.status()["twilight"])
        self.assertTrue(mgr.is_target_safe(mag=12.0))
        self.assertTrue(mgr.is_target_safe(mag=None))

    def test_civil_twilight_restricts_to_bright_targets(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-10.0):
            mgr._run_dawn_check()
        self.assertTrue(mgr.is_safe())               # stays open, not parked
        self.assertEqual(tel.park_calls, 0)
        self.assertTrue(mgr.status()["twilight"])
        self.assertTrue(mgr.is_target_safe(mag=1.0))  # bright — allowed
        self.assertFalse(mgr.is_target_safe(mag=8.0))  # faint — blocked
        self.assertFalse(mgr.is_target_safe(mag=None))  # unknown — blocked

    def test_past_civil_twilight_still_parks(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-2.0):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        self.assertEqual(tel.park_calls, 1)
        self.assertFalse(mgr.is_target_safe(mag=1.0))  # parked — nothing is safe

    def test_dusk_clear_into_twilight_sets_bright_only(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-2.0):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        with patch("alpaca.safety_manager._solar_elevation", return_value=-10.0):
            mgr._run_dawn_clear()
        self.assertTrue(mgr.is_safe())
        self.assertTrue(mgr.status()["twilight"])
        self.assertTrue(mgr.is_target_safe(mag=1.0))
        self.assertFalse(mgr.is_target_safe(mag=8.0))


class PointingSafetyTest(unittest.TestCase):
    def test_horizon_mask_interpolates(self):
        mgr = SafetyManager(config={"safety": {
            "observer": {},
            "horizon_mask": [[10, 0], [30, 90], [10, 180], [10, 270]],
        }})
        self.assertFalse(mgr.is_pointing_safe(15.0, 90.0))   # needs 30°
        self.assertTrue(mgr.is_pointing_safe(35.0, 90.0))
        self.assertAlmostEqual(mgr.min_safe_altitude(45.0), 20.0, places=1)

    def test_empty_mask_allows_everything(self):
        mgr = SafetyManager(config={"safety": {"observer": {}}})
        self.assertTrue(mgr.is_pointing_safe(0.5, 123.0))


if __name__ == "__main__":
    unittest.main()
