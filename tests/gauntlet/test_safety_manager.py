"""Gauntlet: SafetyManager vs. dying hardware and dawn (F5, F12 adjacent).

The watchdog must park on prolonged disconnect, park at dawn, recover the
latch at dusk, and never double-park.  Exercised synchronously by calling
the check methods the monitor thread runs, with a programmable telescope.
"""

import time
import unittest
from unittest.mock import patch

from alpaca import safety_manager
from alpaca.safety_manager import SafetyManager


class FakeTelescope:
    """Programmable ALPACA telescope double."""

    def __init__(self):
        self.reachable = True
        self.reconnectable = False
        self.park_calls = 0
        self.park_raises = False
        # Mirrors ALPACA Connected: HTTP can succeed while Value=false.
        self.device_connected = True
        # Mirrors ALPACA AtPark / Telescope.park() results (#203).
        self.at_park = False
        self.park_result = "parked"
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

    def is_parked(self):
        if not self.reachable or not self.device_connected:
            raise ConnectionError("telescope unreachable")
        return self.at_park

    def park(self):
        if self.park_raises:
            raise RuntimeError("park command failed")
        self.park_calls += 1
        if self.park_result == "tracking_stopped":
            self.at_park = False
            return "tracking_stopped"
        self.at_park = True
        return "parked"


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
        self.assertFalse(mgr.is_safe())          # latch held even though park raised
        self.assertEqual(mgr.status()["reason"], "test failure")
        self.assertFalse(mgr.status()["parked"])  # but never claim a parked mount

    def test_tracking_only_park_does_not_claim_parked(self):
        """A Seestar has no Park; stopping tracking is not a parked mount (#273)."""
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        self.assertFalse(mgr.is_safe())
        self.assertFalse(mgr.status()["parked"])
        self.assertFalse(tel.at_park)

    def test_parked_state_follows_mount_after_unpark(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("high wind")
        self.assertTrue(mgr.status()["parked"])
        # Someone unparks the mount by hand; the next live heartbeat must agree.
        tel.at_park = False
        tel.device_connected = True
        mgr._run_connection_check()
        # The atpark refresh is asynchronous; wait for it to finish.
        for _ in range(200):
            with mgr._lock:
                done = mgr._park_refresh_pending is None
            if done and not mgr.status()["parked"]:
                break
            time.sleep(0.01)
        self.assertFalse(mgr.status()["parked"])
        self.assertFalse(mgr.is_safe())  # non-unreachable latch is still held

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
        tel.at_park = False  # the live mount is not parked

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

    def test_stop_after_live_heartbeat_recovery_parks_again(self):
        """A recovered unreachable stop must not swallow the next stop."""
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        tel.device_connected = True
        tel.at_park = False

        mgr._run_connection_check()      # live heartbeat clears the latch
        self.assertTrue(mgr.is_safe())

        mgr.emergency_park("high wind")
        self.assertFalse(mgr.is_safe())
        self.assertEqual(mgr.status()["reason"], "high wind")
        self.assertEqual(tel.park_calls, 2)

    def test_stop_after_reconnect_recovery_parks_again(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("telescope unreachable for 606s (timeout=600s)")
        tel.reconnectable = True

        mgr._run_connection_check()      # reconnect clears the latch
        self.assertTrue(mgr.is_safe())

        mgr.emergency_park("dawn — sun 5.0° > threshold -6.0° (civil)")
        self.assertFalse(mgr.is_safe())
        self.assertEqual(tel.park_calls, 2)

    def test_live_heartbeat_does_not_clear_other_safety_latches(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("high wind")
        tel.device_connected = True  # live heartbeat ok must not clear non-unreachable

        mgr._run_connection_check()

        self.assertFalse(mgr.is_safe())
        self.assertEqual(mgr.status()["reason"], "high wind")


class SunTrendTest(unittest.TestCase):
    def test_falling_sun_is_setting(self):
        with patch("alpaca.safety_manager._solar_elevation",
                   side_effect=[-1.0, -5.0]):
            self.assertTrue(safety_manager._sun_is_setting(0.0, 0.0, 0.0))

    def test_rising_sun_is_not_setting(self):
        with patch("alpaca.safety_manager._solar_elevation",
                   side_effect=[-5.0, -1.0]):
            self.assertFalse(safety_manager._sun_is_setting(0.0, 0.0, 0.0))


class DawnParkTest(unittest.TestCase):
    def test_evening_twilight_stop_is_not_labelled_dawn(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-4.2), \
             patch("alpaca.safety_manager._sun_is_setting", return_value=True):
            mgr._run_dawn_check()
        status = mgr.status()
        self.assertFalse(status["safe"])
        self.assertTrue(status["reason"].startswith("twilight (evening)"),
                        status["reason"])
        self.assertNotIn("dawn", status["reason"])
        self.assertIn("-4.2", status["reason"])
        self.assertEqual(tel.park_calls, 1)

    def test_evening_twilight_latch_autoclears_when_sun_drops(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=-4.2), \
             patch("alpaca.safety_manager._sun_is_setting", return_value=True):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        with patch("alpaca.safety_manager._solar_elevation", return_value=-10.0):
            mgr._run_dawn_clear()
        self.assertTrue(mgr.is_safe())

    def test_sun_above_threshold_parks(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        with patch("alpaca.safety_manager._solar_elevation", return_value=+5.0):
            mgr._run_dawn_check()
        self.assertFalse(mgr.is_safe())
        self.assertTrue(mgr.status()["reason"].startswith("dawn"))
        self.assertEqual(tel.park_calls, 1)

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



class ParkStateRaceTest(unittest.TestCase):
    """#273 follow-ups: parked state and shutdown waits around an in-flight park."""

    def test_refresh_is_not_started_during_an_in_flight_park(self):
        tel = FakeTelescope()
        tel.at_park = True
        mgr = _mgr(tel)
        with mgr._lock:
            mgr._park_in_flight_count = 1
            mgr._parked = False
        mgr._sync_parked_from_mount()
        self.assertFalse(mgr._park_refresh_pending)
        time.sleep(0.05)
        self.assertFalse(mgr.status()["parked"])

    def test_park_completion_invalidates_earlier_refreshes(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        before = mgr._park_generation
        mgr.emergency_park("high wind")
        self.assertEqual(mgr._park_generation, before + 2)
        self.assertTrue(mgr.status()["parked"])

    def test_latched_episode_keeps_a_non_clearing_reason(self):
        mgr = _mgr(FakeTelescope())
        mgr.emergency_park("high wind")
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        self.assertEqual(mgr.status()["reason"], "high wind")

    def test_cloud_stop_is_not_swallowed_by_an_auto_clearing_stop(self):
        calls = []
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr._on_unsafe = lambda: calls.append(mgr.status()["reason"])
        evening = "twilight (evening) — sun -4.2° > threshold -6.0° (civil)"
        mgr.emergency_park(evening)
        mgr.emergency_park("cloud disconnected for 600 s")
        self.assertEqual(mgr.status()["reason"], "cloud disconnected for 600 s")
        self.assertEqual(tel.park_calls, 1)  # no second park
        for _ in range(200):  # the reason update is published off-thread
            if calls and calls[-1] == "cloud disconnected for 600 s":
                break
            time.sleep(0.01)
        self.assertEqual(calls[-1], "cloud disconnected for 600 s")

    def test_park_start_keeps_the_last_mount_observation(self):
        tel = FakeTelescope()
        tel.park_raises = True
        mgr = _mgr(tel)
        with mgr._lock:
            mgr._parked = True  # a heartbeat already saw atpark=true
        mgr.emergency_park("test failure")
        self.assertTrue(mgr.status()["parked"])

    def test_old_telescope_refresh_does_not_block_its_replacement(self):
        old, new = FakeTelescope(), FakeTelescope()
        new.at_park = True
        mgr = _mgr(old)
        mgr.attach_telescope(new)
        with mgr._lock:
            mgr._park_refresh_pending = old  # old read still outstanding
        mgr._sync_parked_from_mount()
        for _ in range(200):
            if mgr.status()["parked"]:
                break
            time.sleep(0.01)
        self.assertTrue(mgr.status()["parked"])

    def test_nested_sigterm_during_own_park_returns_without_exit(self):
        import threading
        mgr = _mgr(FakeTelescope())
        with mgr._lock:
            mgr._park_owner_threads = mgr._park_owner_threads | {threading.get_ident()}
        mgr._handle_sigterm(15, None)  # must not raise SystemExit
        self.assertTrue(mgr._exit_after_park)

    def test_nested_signal_on_park_owner_thread_does_not_wait(self):
        import threading
        mgr = _mgr(FakeTelescope())
        with mgr._lock:
            mgr._park_latched = True
            mgr._park_in_flight_count = 1
            mgr._park_owner_threads = mgr._park_owner_threads | {threading.get_ident()}
        with patch.object(safety_manager, "_PARK_WAIT_S", 5.0):
            t0 = time.monotonic()
            mgr._emergency_park("SIGTERM", wait_if_inflight=True)
            self.assertLess(time.monotonic() - t0, 1.0)

    def test_signal_waits_for_a_park_on_another_thread(self):
        mgr = _mgr(FakeTelescope())
        with mgr._lock:
            mgr._park_latched = True
            mgr._park_in_flight_count = 1
            mgr._park_owner_threads = mgr._park_owner_threads | {-1}
        with patch.object(safety_manager, "_PARK_WAIT_S", 0.2):
            t0 = time.monotonic()
            mgr._emergency_park("SIGTERM", wait_if_inflight=True)
            self.assertGreaterEqual(time.monotonic() - t0, 0.15)

    def test_failed_park_does_not_assert_an_unparked_mount_after_the_fact(self):
        tel = FakeTelescope()
        tel.park_raises = True
        mgr = _mgr(tel)
        mgr.emergency_park("test failure")
        self.assertFalse(mgr.status()["parked"])  # reset at park start only
        # The mount parked anyway; the next refresh is allowed to record it.
        tel.at_park = True
        tel.device_connected = True
        mgr._sync_parked_from_mount()
        for _ in range(50):
            if mgr.status()["parked"]:
                break
            time.sleep(0.01)
        self.assertTrue(mgr.status()["parked"])

    def test_late_reason_update_does_not_fire_after_reset(self):
        import threading
        calls = []
        gate = threading.Event()
        real_start = threading.Thread.start

        def delayed_start(t):
            if t.name == "safety-reason-update":
                def run():
                    gate.wait(5)
                    t._target(*t._args, **t._kwargs)
                return real_start(threading.Thread(target=run, daemon=True))
            return real_start(t)

        mgr = _mgr(FakeTelescope())
        mgr._on_unsafe = lambda: calls.append(mgr.status()["reason"])
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        n_before = len(calls)
        wrappers = []
        real_thread = threading.Thread

        def delayed_start2(t):
            if t.name == "safety-reason-update":
                def run():
                    gate.wait(5)
                    t._target(*t._args, **t._kwargs)
                w = real_thread(target=run, daemon=True)
                wrappers.append(w)
                return real_start(w)
            return real_start(t)

        with patch.object(threading.Thread, "start", delayed_start2):
            mgr.emergency_park("cloud disconnected for 600 s")
        mgr.reset()
        gate.set()
        self.assertEqual(len(wrappers), 1)
        wrappers[0].join(5)
        self.assertFalse(wrappers[0].is_alive())
        self.assertTrue(mgr.is_safe())
        self.assertEqual(len(calls), n_before)

    def test_shutdown_wait_covers_park_and_atpark_budgets(self):
        self.assertGreaterEqual(safety_manager._PARK_WAIT_S, 360.0)

class ParkOutcomeStatusTest(unittest.TestCase):
    """#273/#279: status names the park outcome, not just a latch."""

    def test_status_reports_tracking_stopped_outcome(self):
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        status = mgr.status()
        self.assertFalse(status["parked"])
        self.assertTrue(status["park_attempted"])
        self.assertEqual(status["park_state"], "tracking_stopped")

    def test_status_reports_parked_outcome(self):
        tel = FakeTelescope()
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening)")
        status = mgr.status()
        self.assertTrue(status["parked"])
        self.assertEqual(status["park_state"], "parked")

    def test_status_reports_failed_outcome(self):
        tel = FakeTelescope()
        tel.park_raises = True
        mgr = _mgr(tel)
        mgr.emergency_park("test failure")
        status = mgr.status()
        self.assertTrue(status["park_attempted"])
        self.assertFalse(status["parked"])
        self.assertEqual(status["park_state"], "failed")

    def test_duplicate_trigger_keeps_the_first_outcome(self):
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening)")
        tel.park_result = "parked"
        mgr.emergency_park("cloud disconnect")
        self.assertEqual(tel.park_calls, 1)
        self.assertEqual(mgr.status()["park_state"], "tracking_stopped")

    def test_outcome_clears_with_the_latch(self):
        tel = FakeTelescope()
        tel.park_result = "tracking_stopped"
        mgr = _mgr(tel)
        mgr.emergency_park("twilight (evening)")
        with patch("alpaca.safety_manager._solar_elevation", return_value=-25.0):
            mgr._run_dawn_clear()
        status = mgr.status()
        self.assertTrue(status["safe"])
        self.assertFalse(status["park_attempted"])
        self.assertIsNone(status["park_state"])
        mgr.reset()
        self.assertIsNone(mgr.status()["park_state"])


if __name__ == "__main__":
    unittest.main()


class ParkEpisodeFollowupTest(unittest.TestCase):
    def test_upgrade_notice_survives_normal_park_completion(self):
        import threading
        calls = []
        gate = threading.Event()
        real_start = threading.Thread.start
        wrappers = []

        def delayed_start(t):
            if t.name == "safety-reason-update":
                def run():
                    gate.wait(5)
                    t._target(*t._args, **t._kwargs)
                w = threading.Thread(target=run, daemon=True)
                wrappers.append(w)
                return real_start(w)
            return real_start(t)

        mgr = _mgr(FakeTelescope())
        mgr._on_unsafe = lambda: calls.append(mgr.status()["reason"])
        mgr.emergency_park("twilight (evening) — sun -4.2° > threshold -6.0° (civil)")
        with mgr._lock:
            mgr._park_in_flight_count = 1  # park still running when cloud times out
        with patch.object(threading.Thread, "start", delayed_start):
            mgr.emergency_park("cloud disconnected for 600 s")
        with mgr._lock:
            mgr._park_in_flight_count = 0
            mgr._park_generation += 1  # normal park completion bumps this
        gate.set()
        self.assertEqual(len(wrappers), 1)
        wrappers[0].join(5)
        self.assertFalse(wrappers[0].is_alive())
        self.assertIn("cloud disconnected for 600 s", calls)

    def test_shutdown_waits_for_outstanding_park_after_reset(self):
        import threading
        mgr = _mgr(FakeTelescope())
        mgr.emergency_park("cloud disconnected for 600 s")
        with mgr._lock:
            mgr._park_in_flight_count = 1  # original park still finishing
        mgr.reset()
        released = threading.Event()

        def finish():
            time.sleep(0.3)
            with mgr._park_condition:
                # Mark completion before the waiter can observe the count.
                released.set()
                mgr._park_in_flight_count = 0
                mgr._park_condition.notify_all()

        threading.Thread(target=finish, daemon=True).start()
        mgr._emergency_park("SIGTERM", wait_if_inflight=True)
        self.assertTrue(released.is_set(), "shutdown returned before the earlier park finished")

    def test_nested_signal_check_does_not_need_the_lock(self):
        import threading
        mgr = _mgr(FakeTelescope())
        mgr._park_owner_threads = mgr._park_owner_threads | {threading.get_ident()}
        mgr._lock.acquire()  # the interrupted frame holds the lock
        try:
            # Called on the owning thread itself, as a nested signal would be.
            self.assertTrue(mgr._signal_interrupts_own_park())
        finally:
            mgr._lock.release()
