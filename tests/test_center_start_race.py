"""POST /api/center/run marks the run started before it returns.

The run itself happens on a background thread. Before this fix that thread
set running=True, so a status read right after the request could see the
idle state (or the last run's result) and an agent polling for
running=False took it as this run's outcome. Two quick requests could also
both pass the running check and start two threads driving the mount.
"""

import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from src import dashboard as dash
from src.control_lock import ControlLock


class CenterStartRaceTest(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.real_bg = dash._run_centering_bg

        def held_worker(*args, **kwargs):
            self.gate.wait(10)
            return self.real_bg(*args, **kwargs)

        prev = dict(dash._center_state)
        self.addCleanup(lambda: (dash._center_state.clear(), dash._center_state.update(prev)))
        with dash._center_lock:
            dash._center_state.update({"running": False, "result": {"success": True},
                                       "error": None, "iterations": []})

        def slow_body(*args, **kwargs):
            self.entered.set()
            self.release.wait(10)
            with dash._center_lock:
                dash._center_state["result"] = {"success": True, "args": list(args[:2])}

        patches = [
            patch.object(dash, "_tel", MagicMock()),
            patch.object(dash, "_cam", MagicMock()),
            patch.object(dash, "_scan_state", {"running": False}),
            patch.object(dash, "_focus_state", {"running": False}),
            patch.object(dash, "_sched_state", {"running": False}),
            patch.object(dash, "_preview_commands_allowed", lambda: True),
            patch.object(dash, "_slew_rejection", lambda *a, **k: None),
            patch.object(dash, "_center_run_body", slow_body),
            # Hold each worker before it does anything, so the tests see what
            # the request alone has done by the time it returns.
            patch.object(dash, "_run_centering_bg", held_worker),
            # A fresh lock, so no other test's holder refuses these requests.
            patch.object(dash, "_control_lock", ControlLock()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        # Runs first: let every started worker finish before the patches and
        # the shared state are restored, so no late write leaks into the
        # next test.
        self.addCleanup(self._finish_workers)
        self.client = dash.app.test_client()

    def _finish_workers(self):
        self.gate.set()
        self.release.set()
        for t in threading.enumerate():
            if t.name == "auto-center":
                t.join(10)

    def _status(self):
        return self.client.get("/api/center/status").get_json()

    def test_status_shows_the_new_run_as_soon_as_the_request_returns(self):
        before = self._status()["run_id"]
        r = self.client.post("/api/center/run", json={"ra": 5.0, "dec": 20.0, "force": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        run_id = r.get_json()["run_id"]
        st = self._status()
        self.assertEqual(run_id, before + 1)
        self.assertEqual(st["run_id"], run_id)
        self.assertTrue(st["running"])
        self.assertIsNone(st["result"], "the last run's result must not show as this run's")
        self.gate.set()
        self.release.set()
        end = time.monotonic() + 5
        while self._status()["running"] and time.monotonic() < end:
            time.sleep(0.02)
        st = self._status()
        self.assertFalse(st["running"])
        self.assertEqual(st["result"]["args"], [75.0, 20.0])

    def test_a_second_request_is_refused_while_the_first_starts(self):
        r1 = self.client.post("/api/center/run", json={"ra": 5.0, "dec": 20.0, "force": True})
        r2 = self.client.post("/api/center/run", json={"ra": 6.0, "dec": 20.0, "force": True})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 409, r2.get_json())
        self.gate.set()
        self.assertTrue(self.entered.wait(5))

    def test_a_crash_before_the_solver_still_ends_the_run_with_a_reason(self):
        def broken_body(*args, **kwargs):
            raise RuntimeError("config unreadable")

        with patch.object(dash, "_center_run_body", broken_body):
            self.real_bg(75.0, 20.0, 3.0, 3.0, 4, 0.0)
        st = self._status()
        self.assertFalse(st["running"])
        self.assertIn("config unreadable", st["error"])


    def test_a_finished_run_does_not_mark_a_newer_run_idle(self):
        """An older run's thread finishing after a newer run was claimed must
        leave the newer run marked running."""
        def quick_body(*args, **kwargs):
            # The old run is already shown as ended (as its body used to do
            # itself) and a new request claims the next run before this
            # thread's own finalizer runs.
            with dash._center_lock:
                dash._center_state["running"] = False
                newer = dash._claim_center_run(80.0, 10.0)
            self.assertIsNotNone(newer)

        with dash._center_lock:
            dash._center_state["running"] = False
            old = dash._claim_center_run(75.0, 20.0)
        with patch.object(dash, "_center_run_body", quick_body):
            self.real_bg(75.0, 20.0, 3.0, 3.0, 4, 0.0, claimed_run_id=old)
        st = self._status()
        self.assertEqual(st["run_id"], old + 1)
        self.assertTrue(st["running"], "the older run cleared the newer run's flag")


if __name__ == "__main__":
    unittest.main()
