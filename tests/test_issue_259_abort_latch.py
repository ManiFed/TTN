"""#259: an aborted schedule stays aborted, and cloud interrupts never take
the mount from directed work or while ``cloud.auto_run_plans`` is off.

Starfront 2026-12-10: ``node_schedule_abort`` answered ok at 8:04 PM ET; at
8:21 PM a cloud interrupt batch (13 items, source "interrupt") started a new
runner, stopped the running SS Cyg stack and slewed to TOI-4137 b, with
``cloud.auto_run_plans: false`` in the config.
"""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash

INTERRUPT = {"name": "TOI-4137 b", "ra": 5.174167, "dec": 70.392222,
             "mag": 11.5, "time_critical": True, "reason": "transit"}


def _drain():
    while not dash._interrupt_queue.empty():
        dash._interrupt_queue.get_nowait()


class _Base(unittest.TestCase):
    def setUp(self):
        _drain()
        dash._clear_sched_abort_latch("test")
        dash._control_lock.reset()
        with dash._sched_lock:
            dash._sched_state.update({"running": False, "cancelled": False,
                                      "current_phase": "", "source": ""})
        with dash._stack_lock:
            self._stack_running = dash._stack_state.get("running")
            dash._stack_state["running"] = False
        for p in (
            patch.object(dash, "_tonight_allows_observing", return_value=True),
            patch.object(dash, "_science_capture_active", return_value=False),
            patch.object(dash, "_load_config",
                         return_value={"cloud": {"auto_run_plans": True}}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        _drain()
        dash._clear_sched_abort_latch("test")
        dash._control_lock.reset()
        with dash._stack_lock:
            dash._stack_state["running"] = bool(self._stack_running)
        with dash._sched_lock:
            dash._sched_state.update({"running": False, "cancelled": False})


class AbortLatchTest(_Base):
    def test_abort_holds_and_drops_queued_interrupts(self):
        dash._on_cloud_interrupt(dict(INTERRUPT, time_critical=False))
        self.assertEqual(dash._interrupt_queue.qsize(), 1)
        body = dash.app.test_client().delete("/api/schedule/abort").get_json()
        self.assertTrue(body["ok"])
        self.assertIsNotNone(body["held_until"])
        self.assertTrue(dash._sched_abort_latched())
        self.assertTrue(dash._interrupt_queue.empty())
        status = dash.app.test_client().get("/api/schedule/status").get_json()
        self.assertTrue(status["abort_latched"])

    def test_interrupt_after_abort_is_not_queued(self):
        dash._set_sched_abort_latch("test abort")
        dash._on_cloud_interrupt(INTERRUPT)
        self.assertTrue(dash._interrupt_queue.empty())

    def test_cloud_plan_after_abort_does_not_start(self):
        runner = MagicMock()
        dash._set_sched_abort_latch("test abort")
        items = [{"target": "TOI-4137 b", "ra": 5.17, "dec": 70.39,
                  "expDur": 30, "expCount": 10}]
        with patch.object(dash, "_validate_schedule_items", return_value=(items, None)), \
                patch.object(dash, "_aavso_research_block_reason", return_value=None), \
                patch.object(dash, "_run_schedule_bg", runner), \
                patch.object(dash, "_cloud", None):
            dash._on_cloud_plan(items)
            time.sleep(0.2)
        runner.assert_not_called()

    def test_operator_start_clears_the_hold(self):
        started = threading.Event()
        dash._set_sched_abort_latch("test abort")
        items = [{"target": "SS Cyg", "ra": 21.71, "dec": 43.59,
                  "expDur": 30, "expCount": 10}]
        with patch.object(dash, "_validate_schedule_items", return_value=(items, None)), \
                patch.object(dash, "_aavso_research_block_reason", return_value=None), \
                patch.object(dash, "_run_schedule_bg",
                             side_effect=lambda *a, **k: started.set()), \
                patch.object(dash, "_cloud", None):
            dash._manual_plan_start.active = True
            try:
                dash._on_cloud_plan(items)
            finally:
                dash._manual_plan_start.active = False
            self.assertTrue(started.wait(5))
        self.assertFalse(dash._sched_abort_latched())

    def test_rearm_and_tonight_accept_clear_the_hold(self):
        dash._set_sched_abort_latch("test abort")
        dash.app.test_client().post("/api/standdown/rearm", json={})
        self.assertFalse(dash._sched_abort_latched())
        dash._set_sched_abort_latch("test abort")
        with patch.object(dash, "_clear_stand_down_latch"):
            dash._on_cloud_tonight({"observing": True, "status": "accepted"})
        self.assertFalse(dash._sched_abort_latched())

    def test_hold_ends_at_local_noon(self):
        now = time.time()
        noon = dash._next_local_noon(now)
        self.assertGreater(noon, now)
        self.assertLessEqual(noon - now, 24 * 3600 + 3600)
        dash._set_sched_abort_latch("test abort")
        with dash._sched_abort_lock:
            dash._sched_abort_until = time.time() - 1
        self.assertFalse(dash._sched_abort_latched())


class InterruptGatesTest(_Base):
    def test_auto_run_off_drops_interrupts(self):
        with patch.object(dash, "_load_config",
                          return_value={"cloud": {"auto_run_plans": False}}):
            dash._on_cloud_interrupt(INTERRUPT)
        self.assertTrue(dash._interrupt_queue.empty())

    def test_time_critical_interrupt_does_not_preempt_directed_work(self):
        with dash._sched_lock:
            dash._sched_state.update({"running": True, "source": "manual"})
        dash._control_lock.acquire("night-agent", label="SS Cyg stack")
        dash._on_cloud_interrupt(INTERRUPT)
        with dash._sched_lock:
            self.assertFalse(dash._sched_state["cancelled"])
        self.assertEqual(dash._interrupt_queue.qsize(), 1)

    def test_time_critical_interrupt_still_preempts_a_plain_schedule(self):
        with dash._sched_lock:
            dash._sched_state.update({"running": True, "source": "cloud"})
        dash._on_cloud_interrupt(INTERRUPT)
        with dash._sched_lock:
            self.assertTrue(dash._sched_state["cancelled"])

    def test_dispatcher_waits_for_a_stack_then_runs(self):
        runner = MagicMock()
        with dash._stack_lock:
            dash._stack_state["running"] = True

        def _finish_stack():
            time.sleep(0.3)
            with dash._stack_lock:
                dash._stack_state["running"] = False

        threading.Thread(target=_finish_stack, daemon=True).start()
        with patch.object(dash, "_INTERRUPT_WAIT_POLL_S", 0.05), \
                patch.object(dash, "_run_schedule_bg", runner):
            t0 = time.monotonic()
            ran = dash._dispatch_interrupt_batch([{"target": "TOI-4137 b"}])
        self.assertTrue(ran)
        self.assertGreaterEqual(time.monotonic() - t0, 0.25)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs["source"], "interrupt")

    def test_dispatcher_drops_a_waiting_batch_after_abort(self):
        runner = MagicMock()
        dash._control_lock.acquire("night-agent", label="directed capture")

        def _abort():
            time.sleep(0.2)
            dash._set_sched_abort_latch("test abort")

        threading.Thread(target=_abort, daemon=True).start()
        with patch.object(dash, "_INTERRUPT_WAIT_POLL_S", 0.05), \
                patch.object(dash, "_run_schedule_bg", runner):
            ran = dash._dispatch_interrupt_batch([{"target": "TOI-4137 b"}])
        self.assertFalse(ran)
        runner.assert_not_called()

    def test_dispatcher_drops_when_auto_run_is_off(self):
        runner = MagicMock()
        with patch.object(dash, "_load_config",
                          return_value={"cloud": {"auto_run_plans": False}}), \
                patch.object(dash, "_run_schedule_bg", runner):
            self.assertFalse(dash._dispatch_interrupt_batch([{"target": "X"}]))
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
