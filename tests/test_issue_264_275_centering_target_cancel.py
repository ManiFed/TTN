"""#264 / #275: auto-centering on a stale target, a goto sent while the mount
is still moving, a run that stalls, and a cancel that does not stop the mount.

Starfront 2026-12-10/11: after ``node_schedule_abort`` every empty-field
recenter for a manually exposed star (RX And, R And, Algol, R Aur, U Ari)
slewed to the aborted plan's last item (TOI-4137 b, RA 77.613°, Dec
+70.391°). ``node_center_cancel`` answered ``ok`` while the mount kept going
there, and ``*_recenter_retry_*.fits`` frames were still written afterwards.
Other runs failed with Seestar 1279 ``equipment_is_moving`` or sat for 15
minutes with no iterations.
"""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash
from alpaca.client import AlpacaError
from alpaca.platesolve import CenteringCancelled, center_on_target_device
from alpaca.telescope import SlewCancelled, Telescope, is_equipment_moving_error

TOI_RA_H = 77.613 / 15.0
TOI_DEC = 70.3911


def _reset_sched():
    with dash._sched_lock:
        dash._sched_state.update({
            "running": False, "cancelled": False, "current_target": "",
            "current_ra": None, "current_dec": None, "current_idx": -1,
        })


def _reset_center():
    with dash._center_lock:
        dash._center_state.update({
            "running": False, "cancelled": False, "iterations": [],
            "result": None, "error": None, "phase": "idle",
            "phase_since": None, "state": "idle", "stall_reason": None,
            "mount_stopped": None,
        })
    dash._recenter_retry_cancel.clear()
    dash._expose_cancel.clear()


class StaleScheduleTargetTest(unittest.TestCase):
    def setUp(self):
        _reset_sched()
        with dash._poor_quality_lock:
            dash._poor_quality_last.clear()
            dash._poor_quality_retries.clear()
        self.addCleanup(_reset_sched)

    def _stale_toi_state(self, running=False):
        with dash._sched_lock:
            dash._sched_state.update({
                "running": running, "cancelled": not running,
                "current_target": "TOI-4137 b",
                "current_ra": TOI_RA_H, "current_dec": TOI_DEC,
            })

    def test_schedule_coords_only_for_running_schedule_of_same_target(self):
        self._stale_toi_state(running=False)
        self.assertEqual(dash._schedule_target_coords("RX And"), (None, None))
        self.assertEqual(dash._schedule_target_coords("TOI-4137 b"), (None, None))
        self._stale_toi_state(running=True)
        self.assertEqual(dash._schedule_target_coords("RX And"), (None, None))
        ra, dec = dash._schedule_target_coords("toi-4137 B")
        self.assertAlmostEqual(ra, 77.613, places=6)
        self.assertAlmostEqual(dec, TOI_DEC, places=6)

    def test_empty_field_reject_never_recenters_on_aborted_plan_target(self):
        self._stale_toi_state(running=False)
        retry = MagicMock()
        rejection = {"rejected": True, "reason_code": "target_off_frame",
                     "target_name": "RX And", "detail": {}}
        with patch.object(dash, "_recenter_and_retry_target", retry), \
                patch.object(dash, "_read_exptime_s", return_value=4.0):
            dash._handle_empty_field_rejection(
                rejection, "/tmp/RX_And_01.fits", {"photometry": {}})
        retry.assert_not_called()
        # The budget is not spent on a recenter that never happened.
        with dash._poor_quality_lock:
            self.assertEqual(dash._poor_quality_retries.get("RX And", 0), 0)

    def test_empty_field_reject_uses_running_schedule_item(self):
        self._stale_toi_state(running=True)
        retry = MagicMock()
        rejection = {"rejected": True, "reason_code": "target_off_frame",
                     "target_name": "TOI-4137 b", "detail": {}}
        with patch.object(dash, "_recenter_and_retry_target", retry), \
                patch.object(dash, "_read_exptime_s", return_value=4.0):
            dash._handle_empty_field_rejection(
                rejection, "/tmp/TOI.fits", {"photometry": {}})
        retry.assert_called_once()
        synthetic = retry.call_args.args[1]
        self.assertAlmostEqual(synthetic["ra_deg"], 77.613, places=6)

    def test_finished_schedule_has_no_current_target(self):
        def _observe(idx, item):
            with dash._sched_lock:
                dash._sched_state.update({
                    "current_target": item["target"],
                    "current_ra": item["ra"], "current_dec": item["dec"]})
            with dash._sched_lock:
                dash._sched_state["cancelled"] = True   # node_schedule_abort

        items = [{"target": "TOI-4137 b", "ra": TOI_RA_H, "dec": TOI_DEC,
                  "expDur": 10, "expCount": 1}]
        with patch.object(dash, "_aavso_research_block_reason", return_value=None), \
                patch.object(dash, "_tonight_allows_observing", return_value=True), \
                patch.object(dash, "_sched_prepare_mount"), \
                patch.object(dash, "_wait_for_link"), \
                patch.object(dash, "_research_window_expired", return_value=False), \
                patch.object(dash, "_run_schedule_observation", _observe), \
                patch.object(dash, "_tel", MagicMock()):
            dash._run_schedule_bg(items, source="manual")
        with dash._sched_lock:
            snap = dict(dash._sched_state)
        self.assertFalse(snap["running"])
        self.assertEqual(snap["current_target"], "")
        self.assertIsNone(snap["current_ra"])
        self.assertIsNone(snap["current_dec"])
        self.assertEqual(snap["last_target"], "TOI-4137 b")


class _ScriptedClient:
    """ALPACA client double for Telescope: scripted Slewing reads."""

    def __init__(self, slewing):
        self.slewing = list(slewing)
        self.puts = []

    def _get(self, attribute, **kw):
        if attribute == "slewing":
            return self.slewing.pop(0) if len(self.slewing) > 1 else self.slewing[0]
        if attribute in ("rightascension", "declination"):
            return 1.0
        if attribute == "tracking":
            return True
        raise AssertionError(attribute)

    def _put(self, action, **kw):
        self.puts.append(action)

    def wait_for_either(self, predicate, timeout, label="", poll_interval=0.5):
        return predicate()

    def wait_for(self, predicate, timeout=120, label="", poll_interval=0.5):
        while not predicate():
            time.sleep(0.01)


class TelescopeCancelTest(unittest.TestCase):
    def test_cancelled_slew_sends_abortslew_and_raises(self):
        tel = Telescope("127.0.0.1", 1)
        tel._c = _ScriptedClient([True])          # never stops on its own
        calls = {"n": 0}

        def cancel():
            calls["n"] += 1
            return calls["n"] >= 2

        with self.assertRaises(SlewCancelled):
            tel.slew_to_coordinates(5.17, 70.39, cancel_check=cancel)
        self.assertIn("slewtocoordinatesasync", tel._c.puts)
        self.assertEqual(tel._c.puts[-1], "abortslew")

    def test_slew_without_cancel_check_is_unchanged(self):
        tel = Telescope("127.0.0.1", 1)
        tel._c = _ScriptedClient([True, False])
        self.assertTrue(tel.slew_to_coordinates(5.17, 70.39))
        self.assertNotIn("abortslew", tel._c.puts)

    def test_equipment_moving_error_is_recognised(self):
        exc = AlpacaError("SlewToCoordinatesAsync equipment_is_moving", 1279)
        self.assertTrue(is_equipment_moving_error(exc))
        self.assertFalse(is_equipment_moving_error(
            AlpacaError("The given key 'RA' was not present in the dictionary", 1279)))
        self.assertFalse(is_equipment_moving_error(ValueError("equipment_is_moving")))


class _MovingTelescope:
    """Still moving from the last goto when centering starts (#264)."""

    def __init__(self, moving_reads=2, refuse_first=False):
        self.moving_reads = moving_reads
        self.refuse_first = refuse_first
        self.gotos = []
        self.slewing_reads = 0

    def is_slewing(self):
        self.slewing_reads += 1
        if self.moving_reads > 0:
            self.moving_reads -= 1
            return True
        return False

    def slew_to_coordinates(self, ra_hours, dec_deg, cancel_check=None):
        self.gotos.append((ra_hours, dec_deg))
        if self.refuse_first and len(self.gotos) == 1:
            self.moving_reads = 1
            raise AlpacaError("SlewToCoordinatesAsync equipment_is_moving", 1279)
        return True


class _Stop(Exception):
    pass


class _StopCamera:
    def expose(self, *a, **k):
        raise _Stop()


class CenteringWaitsForMountTest(unittest.TestCase):
    def setUp(self):
        patcher = patch("alpaca.platesolve.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_goto_waits_until_the_mount_stops(self):
        tel = _MovingTelescope(moving_reads=3)
        with self.assertRaises(_Stop):
            center_on_target_device(tel, _StopCamera(), 325.68, 43.59,
                                    settle_s=0, solver="astap",
                                    solver_path="/bin/echo")
        self.assertEqual(len(tel.gotos), 1)
        self.assertGreaterEqual(tel.slewing_reads, 4)

    def test_equipment_is_moving_refusal_is_retried_once(self):
        tel = _MovingTelescope(moving_reads=0, refuse_first=True)
        with self.assertRaises(_Stop):
            center_on_target_device(tel, _StopCamera(), 325.68, 43.59,
                                    settle_s=0, solver="astap",
                                    solver_path="/bin/echo")
        self.assertEqual(len(tel.gotos), 2)

    def test_cancel_while_waiting_for_the_mount(self):
        tel = _MovingTelescope(moving_reads=10_000)
        with self.assertRaises(CenteringCancelled):
            center_on_target_device(tel, _StopCamera(), 325.68, 43.59,
                                    settle_s=0, solver="astap",
                                    solver_path="/bin/echo",
                                    cancel_check=lambda: tel.slewing_reads > 2)
        self.assertEqual(tel.gotos, [])

    def test_cancel_during_the_goto_ends_the_run(self):
        class _CancelledGoto(_MovingTelescope):
            def slew_to_coordinates(self, ra_hours, dec_deg, cancel_check=None):
                self.gotos.append((ra_hours, dec_deg, cancel_check))
                raise SlewCancelled("Slew cancelled; mount told to stop")

        tel = _CancelledGoto(moving_reads=0)
        cancel = lambda: False  # noqa: E731
        with self.assertRaises(CenteringCancelled):
            center_on_target_device(tel, _StopCamera(), 325.68, 43.59,
                                    settle_s=0, solver="astap",
                                    solver_path="/bin/echo", cancel_check=cancel)
        # The cancel check reached the mount, so the goto itself can be stopped.
        self.assertIs(tel.gotos[0][2], cancel)


class StallWatchdogTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def test_stuck_phase_cancels_the_run_with_a_reason(self):
        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({
                "running": True, "cancelled": False, "run_id": run_id,
                "phase": "solving", "phase_since": time.time() - 30})
        t = threading.Thread(target=dash._center_stall_watchdog,
                             args=(run_id, 1.0), daemon=True)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            with dash._center_lock:
                if dash._center_state.get("cancelled"):
                    break
            time.sleep(0.05)
        with dash._center_lock:
            self.assertTrue(dash._center_state["cancelled"])
            self.assertIn("while solving", dash._center_state["stall_reason"])
            dash._center_state["running"] = False
        t.join(timeout=5)

    def test_watchdog_leaves_a_progressing_run_alone(self):
        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({
                "running": True, "cancelled": False, "run_id": run_id,
                "phase": "slewing", "phase_since": time.time()})
        t = threading.Thread(target=dash._center_stall_watchdog,
                             args=(run_id, 60.0), daemon=True)
        t.start()
        time.sleep(0.7)
        with dash._center_lock:
            self.assertFalse(dash._center_state["cancelled"])
            dash._center_state["running"] = False
        t.join(timeout=10)


class CancelEndpointTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)
        self.client = dash.app.test_client()

    def test_cancel_waits_for_the_run_and_says_it_stopped(self):
        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({"running": True, "cancelled": False,
                                       "run_id": run_id, "phase": "slewing"})

        def _run_unwinds():
            while True:
                with dash._center_lock:
                    if dash._center_state["cancelled"]:
                        dash._center_state["mount_stopped"] = True
                        dash._center_state["running"] = False
                        return
                time.sleep(0.05)

        threading.Thread(target=_run_unwinds, daemon=True).start()
        resp = self.client.delete("/api/center/run")
        body = resp.get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["stopped"])
        self.assertTrue(dash._recenter_retry_cancel.is_set())

    def test_cancel_reports_a_run_that_has_not_stopped(self):
        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({"running": True, "cancelled": False,
                                       "run_id": run_id, "phase": "solving"})
        with patch.object(dash, "_CENTER_CANCEL_WAIT_S", 0.3):
            body = self.client.delete("/api/center/run").get_json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["stopped"])
        self.assertIn("solving", body["message"])
        status = self.client.get("/api/center/status").get_json()
        self.assertEqual(status["state"], "cancelling")
        self.assertNotIn("stall_reason", status)

    def test_cancel_does_not_say_stopped_while_the_mount_still_moves(self):
        # The run's thread exited, but its AbortSlew failed: the mount may
        # still be driving to the target, so the answer must not say stopped.
        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({"running": True, "cancelled": False,
                                       "run_id": run_id, "phase": "slewing"})

        def _run_unwinds():
            while True:
                with dash._center_lock:
                    if dash._center_state["cancelled"]:
                        dash._center_state["mount_stopped"] = False
                        dash._center_state["running"] = False
                        return
                time.sleep(0.05)

        threading.Thread(target=_run_unwinds, daemon=True).start()
        body = self.client.delete("/api/center/run").get_json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["stopped"])
        self.assertIs(body["mount_stopped"], False)
        self.assertIn("did not confirm", body["message"])

    def test_cancel_with_no_run_still_stops_a_pending_retry_frame(self):
        body = self.client.delete("/api/center/run").get_json()
        self.assertTrue(body["ok"])
        self.assertTrue(dash._recenter_retry_cancel.is_set())


class RetryFrameAfterCancelTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def _run(self, centering):
        cam = MagicMock()
        capture = MagicMock()
        cfg = {"photometry": {"target": {"name": "R Tri", "ra_deg": 39.53,
                                         "dec_deg": 34.26}}}
        with patch.object(dash, "_science_capture_active", return_value=False), \
                patch.object(dash, "_stand_down_latched", return_value=False), \
                patch.object(dash, "_slew_rejection", return_value=None), \
                patch.object(dash, "_tel", MagicMock()), \
                patch.object(dash, "_cam", cam), \
                patch.object(dash, "_run_centering_bg", centering), \
                patch.object(dash, "_capture_image", capture), \
                patch.object(dash, "_enqueue_photometry"):
            dash._recenter_and_retry_target("R Tri", {}, cfg, retry_exp_dur=4.0)
        return cam, capture

    def test_cancel_after_centering_finished_skips_the_retry_frame(self):
        def centering(*a, **k):
            with dash._center_lock:
                dash._center_state.update({"result": {"success": True},
                                           "error": None})
            dash._recenter_retry_cancel.set()      # node_center_cancel lands now

        cam, capture = self._run(centering)
        cam.expose.assert_not_called()
        capture.assert_not_called()

    def test_abort_during_the_retry_exposure_writes_no_frame(self):
        def centering(*a, **k):
            with dash._center_lock:
                dash._center_state.update({"result": {"success": True},
                                           "error": None})

        cam = MagicMock()

        def expose(*a, **k):
            dash._expose_cancel.set()              # node_abort_exposure
            self.assertTrue(k["cancel_check"]())

        cam.expose.side_effect = expose
        capture = MagicMock()
        cfg = {"photometry": {"target": {"name": "R Tri", "ra_deg": 39.53,
                                         "dec_deg": 34.26}}}
        with patch.object(dash, "_science_capture_active", return_value=False), \
                patch.object(dash, "_stand_down_latched", return_value=False), \
                patch.object(dash, "_slew_rejection", return_value=None), \
                patch.object(dash, "_tel", MagicMock()), \
                patch.object(dash, "_cam", cam), \
                patch.object(dash, "_run_centering_bg", centering), \
                patch.object(dash, "_capture_image", capture), \
                patch.object(dash, "_enqueue_photometry"):
            dash._recenter_and_retry_target("R Tri", {}, cfg, retry_exp_dur=4.0)
        cam.expose.assert_called_once()
        capture.assert_not_called()

    def test_uncancelled_retry_still_takes_its_frame(self):
        def centering(*a, **k):
            with dash._center_lock:
                dash._center_state.update({"result": {"success": True},
                                           "error": None})

        cam, capture = self._run(centering)
        cam.expose.assert_called_once()
        capture.assert_called_once()



class ConfirmMountStoppedTest(unittest.TestCase):
    """#275: a cancelled run reports stopped only once the mount says so."""

    def test_still_mount_is_confirmed_without_an_abort(self):
        tel = MagicMock()
        tel.slewing_state.return_value = False
        with patch.object(dash, "_tel", tel):
            self.assertIs(dash._confirm_mount_stopped(timeout_s=0.5), True)
        tel.abort_slew.assert_not_called()

    def test_moving_mount_is_aborted_and_then_confirmed(self):
        tel = MagicMock()
        tel.slewing_state.side_effect = [True, False]
        with patch.object(dash, "_tel", tel):
            self.assertIs(dash._confirm_mount_stopped(timeout_s=2.0), True)
        tel.abort_slew.assert_called_once()

    def test_failed_abort_is_not_a_stop(self):
        tel = MagicMock()
        tel.slewing_state.return_value = True
        tel.abort_slew.side_effect = AlpacaError("abortslew failed")
        with patch.object(dash, "_tel", tel):
            self.assertIs(dash._confirm_mount_stopped(timeout_s=0.5), False)

    def test_mount_that_keeps_moving_is_not_a_stop(self):
        tel = MagicMock()
        tel.slewing_state.return_value = True
        with patch.object(dash, "_tel", tel):
            self.assertIs(dash._confirm_mount_stopped(timeout_s=0.5), False)

    def test_unreadable_mount_is_unknown(self):
        tel = MagicMock()
        tel.slewing_state.side_effect = AlpacaError("no slewing property")
        with patch.object(dash, "_tel", tel):
            self.assertIsNone(dash._confirm_mount_stopped(timeout_s=0.5))


class CancelledRunRecordsMountStateTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def _run(self, body_effect, tel):
        def _body(*a, **k):
            with dash._center_lock:
                dash._center_state["cancelled"] = True
            body_effect()

        run_id = dash._claim_center_run(10.0, 20.0)
        self.assertIsNotNone(run_id)
        with patch.object(dash, "_center_run_body", side_effect=_body), \
                patch.object(dash, "_tel", tel), \
                patch.object(dash, "_center_stall_watchdog", lambda *a: None):
            dash._run_centering_bg(10.0, 20.0, 3.0, 2.0, 3, 1.0,
                                   claimed_run_id=run_id)
        with dash._center_lock:
            return dict(dash._center_state)

    def test_cancelled_run_aborts_a_still_moving_mount(self):
        tel = MagicMock()
        tel.slewing_state.side_effect = [True, False]
        state = self._run(lambda: None, tel)
        tel.abort_slew.assert_called_once()
        self.assertIs(state["mount_stopped"], True)
        self.assertFalse(state["running"])

    def test_cancelled_run_with_failed_abort_records_it(self):
        tel = MagicMock()
        tel.slewing_state.return_value = True
        tel.abort_slew.side_effect = AlpacaError("abortslew failed")
        state = self._run(lambda: None, tel)
        self.assertIs(state["mount_stopped"], False)


class ExposureCancelDuringCenteringTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def test_exposure_cancel_is_reported_as_the_stall_reason(self):
        from alpaca.camera import ExposureCancelled
        with dash._center_lock:
            dash._center_state.update({"running": True, "cancelled": True,
                                       "stall_reason": "Auto-centering stopped: stalled"})
        with patch("alpaca.platesolve.center_on_target_device",
                   side_effect=ExposureCancelled("Exposure cancelled")), \
                patch.object(dash, "_tel", MagicMock()), \
                patch.object(dash, "_cam", MagicMock()):
            try:
                dash._center_run_body(10.0, 20.0, 3.0, 2.0, 3, 1.0)
            except Exception as exc:  # pragma: no cover - surfaced as a failure
                self.fail(f"_center_run_body raised {exc!r}")
        with dash._center_lock:
            self.assertEqual(dash._center_state["error"],
                             "Auto-centering stopped: stalled")


class NullSlewingTest(unittest.TestCase):
    def test_null_slewing_is_unknown_not_stopped(self):
        tel = MagicMock()
        tel.slewing_state.return_value = None
        with patch.object(dash, "_tel", tel):
            self.assertIsNone(dash._confirm_mount_stopped(timeout_s=0.5))

    def test_telescope_reports_null_slewing_as_none(self):
        from alpaca.telescope import Telescope
        t = Telescope.__new__(Telescope)
        t._c = MagicMock()
        t._c._get.return_value = None
        self.assertIsNone(t.slewing_state())
        t._c._get.return_value = False
        self.assertIs(t.slewing_state(), False)


class RepeatCancelTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def test_repeat_cancel_keeps_an_unconfirmed_stop(self):
        with dash._center_lock:
            dash._center_state.update({"run_id": 9001, "running": False,
                                       "cancelled": True,
                                       "mount_stopped": False})
        body = dash.app.test_client().delete("/api/center/run").get_json()
        self.assertFalse(body["stopped"])
        self.assertIs(body["mount_stopped"], False)

    def test_repeat_cancel_after_a_confirmed_stop_says_stopped(self):
        with dash._center_lock:
            dash._center_state.update({"run_id": 9001, "running": False,
                                       "cancelled": True,
                                       "mount_stopped": True})
        body = dash.app.test_client().delete("/api/center/run").get_json()
        self.assertTrue(body["stopped"])

    def test_failed_stop_is_kept_in_the_run_error(self):
        tel = MagicMock()
        tel.slewing_state.return_value = True
        tel.abort_slew.side_effect = AlpacaError("abortslew failed")
        run_id = dash._claim_center_run(10.0, 20.0)

        def _body(*a, **k):
            with dash._center_lock:
                dash._center_state["cancelled"] = True

        with patch.object(dash, "_center_run_body", side_effect=_body), \
                patch.object(dash, "_tel", tel), \
                patch.object(dash, "_center_stall_watchdog", lambda *a: None):
            dash._run_centering_bg(10.0, 20.0, 3.0, 2.0, 3, 1.0,
                                   claimed_run_id=run_id)
        with dash._center_lock:
            self.assertIn("did not confirm", dash._center_state["error"] or "")


class FailedAbortWithUnreadableMountTest(unittest.TestCase):
    """AbortSlew fails during the goto's cancel and Slewing then can't be
    read: the run keeps the abort failure and says the stop is unconfirmed
    (second review on #307)."""

    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)

    def test_abort_failure_and_unconfirmed_stop_are_both_reported(self):
        def _cancelled_goto(*a, **k):
            with dash._center_lock:
                dash._center_state["cancelled"] = True
            try:
                raise SlewCancelled(
                    "Slew cancelled, but AbortSlew failed: timeout")
            except SlewCancelled as exc:
                raise CenteringCancelled(
                    "Auto-centering cancelled during slew") from exc

        tel = MagicMock()
        tel.slewing_state.return_value = None
        run_id = dash._claim_center_run(10.0, 20.0)
        with patch("alpaca.platesolve.center_on_target_device",
                   side_effect=_cancelled_goto), \
                patch.object(dash, "_tel", tel), \
                patch.object(dash, "_cam", MagicMock()), \
                patch.object(dash, "_center_stall_watchdog", lambda *a: None):
            dash._run_centering_bg(10.0, 20.0, 3.0, 2.0, 3, 1.0,
                                   claimed_run_id=run_id)
        with dash._center_lock:
            state = dict(dash._center_state)
        self.assertIsNone(state["mount_stopped"])
        self.assertIn("AbortSlew failed: timeout", state["error"] or "")
        self.assertIn("could not confirm it stopped", state["error"] or "")
        body = dash.app.test_client().delete("/api/center/run").get_json()
        self.assertFalse(body["stopped"])


class WatchdogSetsRetryCancelUnderLockTest(unittest.TestCase):
    def setUp(self):
        _reset_center()
        self.addCleanup(_reset_center)
        self.addCleanup(dash._recenter_retry_cancel.clear)

    def test_retry_cancel_is_set_while_the_center_lock_is_held(self):
        seen = []

        class _Spy:
            def set(self_inner):
                seen.append(dash._center_lock.locked())

        with dash._center_lock:
            run_id = int(dash._center_state.get("run_id") or 0) + 1
            dash._center_state.update({
                "running": True, "cancelled": False, "run_id": run_id,
                "phase": "solving", "phase_since": time.time() - 30})
        with patch.object(dash, "_recenter_retry_cancel", _Spy()):
            t = threading.Thread(target=dash._center_stall_watchdog,
                                 args=(run_id, 1.0), daemon=True)
            t.start()
            deadline = time.time() + 5
            while time.time() < deadline and not seen:
                time.sleep(0.05)
            with dash._center_lock:
                dash._center_state["running"] = False
            t.join(timeout=5)
        self.assertEqual(seen, [True])


if __name__ == "__main__":
    unittest.main()
