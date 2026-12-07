#!/usr/bin/env python3
"""Local schedule refill from cloud after cancel (issue #67)."""

import unittest
from unittest.mock import MagicMock, patch

import src.cloud_communicator as cc_mod
import src.dashboard as dash


class ForceRedeliverTest(unittest.TestCase):
    def test_clears_latch_and_polls(self):
        cloud = cc_mod.CloudCommunicator.__new__(cc_mod.CloudCommunicator)
        cloud._last_plan_id = "plan-abc"
        cloud.status = {"plan_items": 0, "last_plan_id": "plan-abc",
                        "plan_pending_review": False}
        polled = {"n": 0}

        def poll():
            polled["n"] += 1
            cloud._last_plan_id = "plan-abc"
            cloud.status["plan_items"] = 38
            cloud.status["last_plan_id"] = "plan-abc"

        cloud._poll_plan = poll
        out = cloud.force_redeliver_current_plan()
        self.assertTrue(out["ok"])
        self.assertEqual(polled["n"], 1)
        self.assertEqual(out["plan_items"], 38)
        self.assertEqual(out["previous_plan_id"], "plan-abc")


class ScheduleResyncApiTest(unittest.TestCase):
    def setUp(self):
        with dash._sched_lock:
            dash._sched_state.update({
                "running": False, "cancelled": False, "total": 0,
                "current_phase": "", "error": None,
            })

    def test_resync_refuses_when_running(self):
        with dash._sched_lock:
            dash._sched_state["running"] = True
        with patch.object(dash, "_cloud", MagicMock()):
            payload, status = dash._resync_schedule_from_cloud()
        self.assertEqual(status, 409)
        self.assertIn("already running", payload["error"])

    def test_resync_calls_force_redeliver(self):
        cloud = MagicMock()
        cloud.force_redeliver_current_plan.return_value = {
            "ok": True, "plan_id": "p1", "plan_items": 38,
        }
        with patch.object(dash, "_cloud", cloud), \
             patch.object(dash, "_aavso_research_block_reason", return_value=None):
            with dash._sched_lock:
                dash._sched_state["total"] = 38
                dash._sched_state["running"] = True
                dash._sched_state["current_phase"] = "waiting_for_dark"
            # running True would 409 — simulate post-delivery state after callback
            with dash._sched_lock:
                dash._sched_state["running"] = False
            payload, status = dash._resync_schedule_from_cloud()
        cloud.force_redeliver_current_plan.assert_called_once()
        self.assertEqual(status, 200)
        self.assertEqual(payload["plan_items"], 38)

    def test_run_with_empty_body_refills_from_cloud(self):
        cloud = MagicMock()
        cloud.force_redeliver_current_plan.return_value = {
            "ok": True, "plan_id": "p1", "plan_items": 12,
        }
        client = dash.app.test_client()
        with patch.object(dash, "_cloud", cloud), \
             patch.object(dash, "_aavso_research_block_reason", return_value=None):
            with dash._sched_lock:
                dash._sched_state["total"] = 12
                dash._sched_state["running"] = False
            resp = client.post("/api/schedule/run", json={})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body.get("refilled_from_cloud"))
        cloud.force_redeliver_current_plan.assert_called_once()


class ManualResyncIgnoresAutoRunOffTest(unittest.TestCase):
    """An operator-initiated resync/run must start the plan even when
    cloud.auto_run_plans is false, and must never report ok when nothing
    started (previously ok=True / 200 with an empty, idle schedule)."""

    ITEMS = [{"target": "R CrB", "ra": 15.81, "dec": 28.16,
              "expDur": 10, "expCount": 3}]

    def setUp(self):
        with dash._sched_lock:
            dash._sched_state.update({
                "running": False, "cancelled": False, "total": 0,
                "current_phase": "", "error": None,
            })

    def _deliver(self, auto_run):
        """Run _on_cloud_plan with auto_run_plans=auto_run; return whether the
        schedule runner was started."""
        with patch.object(dash, "_validate_schedule_items",
                          return_value=(self.ITEMS, None)), \
             patch.object(dash, "_aavso_research_block_reason",
                          return_value=None), \
             patch.object(dash, "_tonight_allows_observing", return_value=True), \
             patch.object(dash, "_load_config",
                          return_value={"cloud": {"auto_run_plans": auto_run}}), \
             patch.object(dash, "_cloud", MagicMock()), \
             patch.object(dash, "_telemetry", MagicMock()), \
             patch.object(dash, "_store_alternates"), \
             patch.object(dash, "_run_schedule_bg") as runner:
            dash._on_cloud_plan(self.ITEMS, {})
            # the runner is launched on a daemon thread; let it call through
            for _ in range(50):
                if runner.called:
                    break
                import time
                time.sleep(0.02)
            return runner.called

    def test_auto_run_off_defers_unattended_plan(self):
        self.assertFalse(self._deliver(auto_run=False))

    def test_manual_start_flag_overrides_auto_run_off(self):
        dash._manual_plan_start.active = True
        try:
            self.assertTrue(self._deliver(auto_run=False))
        finally:
            dash._manual_plan_start.active = False

    def test_resync_sets_and_clears_manual_flag(self):
        seen = {}
        cloud = MagicMock()

        def redeliver():
            seen["active"] = getattr(dash._manual_plan_start, "active", False)
            with dash._sched_lock:
                dash._sched_state["total"] = 9
            return {"ok": True, "plan_items": 9}

        cloud.force_redeliver_current_plan.side_effect = redeliver
        with patch.object(dash, "_cloud", cloud), \
             patch.object(dash, "_aavso_research_block_reason", return_value=None):
            payload, status = dash._resync_schedule_from_cloud()
        self.assertTrue(seen["active"])
        self.assertFalse(getattr(dash._manual_plan_start, "active", False))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

    def test_resync_is_not_ok_when_nothing_started(self):
        cloud = MagicMock()
        cloud.force_redeliver_current_plan.return_value = {
            "ok": True, "plan_id": "p1", "plan_items": 9,
        }
        with patch.object(dash, "_cloud", cloud), \
             patch.object(dash, "_aavso_research_block_reason", return_value=None), \
             patch.object(dash.time, "sleep"):
            payload, status = dash._resync_schedule_from_cloud()
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["schedule_total"], 0)
        self.assertIn("no local schedule started", payload["error"])

    def test_resync_is_not_ok_when_plan_blocked_by_aavso(self):
        cloud = MagicMock()
        cloud.force_redeliver_current_plan.return_value = {
            "ok": True, "plan_id": "p1", "plan_items": 9,
        }

        def redeliver():
            with dash._sched_lock:
                dash._sched_state.update({
                    "total": 9, "current_phase": "blocked_aavso",
                    "error": "AAVSO not ready"})
            return {"ok": True, "plan_id": "p1", "plan_items": 9}

        cloud.force_redeliver_current_plan.side_effect = redeliver
        with patch.object(dash, "_cloud", cloud), \
             patch.object(dash, "_aavso_research_block_reason", return_value=None), \
             patch.object(dash.time, "sleep"):
            payload, status = dash._resync_schedule_from_cloud()
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])


if __name__ == "__main__":
    unittest.main()
