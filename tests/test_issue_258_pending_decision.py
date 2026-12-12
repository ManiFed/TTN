"""#258: a pending tonight decision is not a stand-down.

Starfront 2026-12-10: the cloud's "Awaiting a decision; the recommendation will
run automatically if nobody answers." (status ``proposed``, observing false)
armed the stand-down latch, so the owner's own ``node_slew`` to SS Cyg was
refused. Clearing it needed a cloud sign-in, and ``tonight_accept`` then also
loaded a 9-item cloud plan nobody had asked for.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import MagicMock, patch

PENDING = {"node_id": "node_1", "night": "2026-12-10", "status": "proposed",
           "observing": False,
           "reason": "Awaiting a decision; the recommendation will run "
                     "automatically if nobody answers."}


class _NodeState(unittest.TestCase):
    def setUp(self):
        import src.dashboard as dash
        self.dash = dash
        dash._clear_stand_down_latch("test")
        with dash._tonight_lock:
            self._saved_tonight = dict(dash._tonight)
        with dash._sched_lock:
            dash._sched_state.update({"running": False, "cancelled": False})
        self.addCleanup(self._restore)

    def _restore(self):
        dash = self.dash
        dash._clear_stand_down_latch("test")
        with dash._tonight_lock:
            dash._tonight.clear()
            dash._tonight.update(self._saved_tonight)
        with dash._sched_lock:
            dash._sched_state.update({"running": False, "cancelled": False})


class PendingDecisionTest(_NodeState):
    def test_pending_decision_does_not_arm_the_latch_or_park(self):
        dash = self.dash
        with dash._sched_lock:
            dash._sched_state["running"] = True
        tel, cam = MagicMock(), MagicMock()
        with patch.object(dash, "_tel", tel), patch.object(dash, "_cam", cam):
            dash._on_cloud_tonight(dict(PENDING))
        self.assertFalse(dash._stand_down_latched())
        tel.park.assert_not_called()
        cam.abort_exposure.assert_not_called()
        with dash._sched_lock:
            self.assertFalse(dash._sched_state["cancelled"])
        # Unattended plans still wait for the decision.
        self.assertFalse(dash._tonight_allows_observing())

    def test_a_decline_still_arms_the_latch_and_says_who(self):
        dash = self.dash
        with patch.object(dash, "_tel", None), patch.object(dash, "_cam", None):
            dash._on_cloud_tonight({"observing": False, "status": "declined",
                                    "reason": "Declined for tonight."})
        self.assertTrue(dash._stand_down_latched())
        detail = dash._stand_down_latch_detail()
        self.assertIn("tonight's intent", detail)
        self.assertIn("Declined for tonight.", detail)
        status = dash.app.test_client().get("/api/standdown").get_json()
        self.assertEqual(status["latch_source"], "tonight")
        self.assertTrue(status["directed_work_blocked"])

    def test_slew_refusal_names_a_local_stand_down(self):
        dash = self.dash
        dash._set_stand_down_latch("owner stopped it", source="local")
        with patch.object(dash, "_science_capture_active", return_value=False), \
                patch.object(dash, "_tel", MagicMock()):
            resp = dash.app.test_client().post(
                "/api/slew", json={"ra": 21.71, "dec": 43.59})
        self.assertEqual(resp.status_code, 409)
        err = resp.get_json()["error"]
        self.assertIn("a stand-down on this node", err)
        self.assertIn("owner stopped it", err)
        self.assertIn("node_rearm", err)

    def test_rearm_clears_without_starting_a_schedule(self):
        dash = self.dash
        dash._set_stand_down_latch("Declined for tonight.", source="tonight")
        with dash._tonight_lock:
            dash._tonight.clear()
            dash._tonight.update({"observing": False, "status": "declined"})
        with patch.object(dash, "_resync_schedule_from_cloud") as resync, \
                patch.object(dash, "_run_schedule_bg") as runner:
            body = dash.app.test_client().post(
                "/api/standdown/rearm", json={"reason": "directed work"}).get_json()
        self.assertTrue(body["ok"])
        self.assertFalse(dash._stand_down_latched())
        self.assertFalse(body["tonight_observing"])
        self.assertIn("No schedule was started", body["message"])
        resync.assert_not_called()
        runner.assert_not_called()


def _call(server, name, args=None):
    result = asyncio.run(server.call_tool(name, args or {}))
    return "".join(getattr(c, "text", "") for c in getattr(result, "content", []))


class WaitingItemTest(_NodeState):
    """An item waiting for its start time does not slew once a decision is
    pending (review on #309)."""

    def test_pending_decision_during_the_start_wait_stops_the_slew(self):
        import threading
        import time
        dash = self.dash
        with dash._tonight_lock:
            dash._tonight.clear()
        tel = MagicMock()

        def _decision_arrives():
            time.sleep(0.3)
            dash._on_cloud_tonight(dict(PENDING))

        threading.Thread(target=_decision_arrives, daemon=True).start()
        item = {"target": "SS Cyg", "ra": 21.71, "dec": 43.59,
                "expDur": 30, "expCount": 1, "startTime": "",
                "starts_at_utc": ""}
        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_start_wait_seconds", return_value=3.0):
            item["startTime"] = "23:59"
            t0 = time.monotonic()
            dash._run_schedule_observation(0, item)
        self.assertLess(time.monotonic() - t0, 2.5)
        tel.begin_slew.assert_not_called()
        with dash._sched_lock:
            self.assertEqual(dash._sched_state["current_item_outcome"], "skipped")
            self.assertIn("tonight intent",
                          dash._sched_state["current_failure_reason"])


class DeviceLockWaitTest(_NodeState):
    """A decision that arrives while the item waits for the device lock also
    stops the slew (second review on #309)."""

    def test_pending_decision_during_the_device_lock_wait_stops_the_slew(self):
        import threading
        dash = self.dash
        with dash._tonight_lock:
            dash._tonight.clear()
        tel = MagicMock()
        item = {"target": "SS Cyg", "ra": 21.71, "dec": 43.59,
                "expDur": 30, "expCount": 1, "startTime": "",
                "starts_at_utc": ""}
        inner = threading.Lock()
        waiting = threading.Event()

        class _SignallingLock:
            """Tells the test when the runner starts waiting for the lock."""

            def __enter__(self):
                waiting.set()
                inner.acquire()
                return self

            def __exit__(self, *exc):
                inner.release()
                return False

        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_device_lock", _SignallingLock()), \
                patch.object(dash, "_start_wait_seconds", return_value=0.0), \
                patch.object(dash, "_slew_rejection", return_value=None), \
                patch.object(dash, "_manual_expose_owns_camera",
                             return_value=False):
            inner.acquire()
            try:
                runner = threading.Thread(
                    target=dash._run_schedule_observation, args=(0, item),
                    daemon=True)
                runner.start()
                # The runner passed the earlier intent check and is waiting
                # for the device lock; only the new guard can stop it now.
                self.assertTrue(waiting.wait(5))
                dash._on_cloud_tonight(dict(PENDING))
            finally:
                inner.release()
            runner.join(5)
        self.assertFalse(runner.is_alive())
        tel.begin_slew.assert_not_called()
        with dash._sched_lock:
            self.assertEqual(dash._sched_state["current_item_outcome"], "skipped")
            self.assertIn("tonight intent",
                          dash._sched_state["current_failure_reason"])


class TonightAcceptWithoutScheduleTest(unittest.TestCase):
    def setUp(self):
        from telescope_mcp.client import AgentClient, CloudClient
        from telescope_mcp.local_server import build_server
        self.agent = MagicMock(spec=AgentClient)
        self.client = MagicMock(spec=CloudClient)
        self.client.base = "https://example.invalid"
        self.client.authenticated = True
        self.agent.get.return_value = {"registered": True, "node_id": "node_1"}
        self.agent.post.return_value = {"ok": True}
        self.client.post.return_value = {"node_id": "node_1", "status": "accepted",
                                         "observing": True}
        self.client.get.return_value = {"nodes": []}
        self.server = build_server(self.agent, self.client)

    def _resync_calls(self):
        return [c for c in self.agent.post.call_args_list
                if c.args and c.args[0] == "/api/schedule/resync"]

    def test_accept_without_schedule_does_not_load_the_plan(self):
        text = _call(self.server, "tonight_accept", {"start_schedule": False})
        self.client.post.assert_called_once()
        self.assertEqual(self._resync_calls(), [])
        self.assertIn("start_schedule is false", text)

    def test_default_accept_still_loads_the_plan(self):
        _call(self.server, "tonight_accept", {})
        self.assertEqual(len(self._resync_calls()), 1)

    def test_node_rearm_posts_to_the_local_rearm_route(self):
        _call(self.server, "node_rearm", {"reason": "slew SS Cyg"})
        self.agent.post.assert_called_with("/api/standdown/rearm",
                                           {"reason": "slew SS Cyg"})


if __name__ == "__main__":
    unittest.main()
