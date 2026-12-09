"""A telescope that drops after connecting is reconnected, and waited for."""

import time
import unittest
from unittest import mock

from src import dashboard

_CFG = {"devices": {"telescope": {"enabled": True}, "camera": {"enabled": True}}}


class LinkRecoveryTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(dashboard, "_tel", object()),
            mock.patch.object(dashboard, "_cam", object()),
            mock.patch.object(dashboard, "_manual_disconnect", False),
            mock.patch.object(dashboard, "_link_degraded_since", None),
            mock.patch.object(dashboard, "_load_config", return_value=_CFG),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        dashboard._link_lost.clear()
        self.addCleanup(dashboard._link_lost.clear)

    def _age_outage(self):
        dashboard._link_degraded_since = (
            time.monotonic() - dashboard._LINK_LOSS_GRACE_S - 1)

    def test_healthy_link_is_left_alone(self):
        self.assertTrue(dashboard._supervisor_devices_ok())

    def test_lost_device_triggers_reconnect_only_after_grace(self):
        dashboard._link_lost.add("telescope")
        self.assertTrue(dashboard._supervisor_devices_ok())
        self._age_outage()
        self.assertFalse(dashboard._supervisor_devices_ok())

    def test_camera_only_drop_does_not_reconnect_everything(self):
        dashboard._link_lost.add("camera")
        self._age_outage()
        self.assertTrue(dashboard._supervisor_devices_ok())

    def test_manual_disconnect_is_respected(self):
        dashboard._link_lost.add("camera")
        with mock.patch.object(dashboard, "_manual_disconnect", True):
            self.assertTrue(dashboard._supervisor_devices_ok())

    def test_schedule_holds_until_link_returns_then_prepares_mount(self):
        dashboard._link_lost.add("telescope")
        with mock.patch.object(dashboard.time, "sleep",
                               side_effect=lambda _: dashboard._link_lost.clear()), \
             mock.patch.object(dashboard, "_sched_cancelled", return_value=False), \
             mock.patch.object(dashboard, "_tonight_allows_observing",
                               return_value=True), \
             mock.patch.object(dashboard, "_sched_prepare_mount") as prepare:
            dashboard._wait_for_link()
        prepare.assert_called_once()

    def test_camera_reconnect_retries_past_a_short_outage(self):
        results = [({"error": "down"}, 502), ({"ok": True}, 200)]
        with mock.patch.object(dashboard, "_do_connect",
                               side_effect=results) as connect, \
             mock.patch.object(dashboard, "_sched_cancelled", return_value=False), \
             mock.patch.object(dashboard.time, "sleep"), \
             mock.patch.dict(dashboard._state,
                             {"server": {"address": "10.0.0.5", "port": 1}}):
            self.assertTrue(dashboard._reconnect_camera_after_drop())
        self.assertEqual(connect.call_count, 2)

    def test_manual_capture_reconnect_ignores_a_stale_schedule_cancel(self):
        """A finished cancelled schedule must not block manual recovery."""
        manual_abort = mock.Mock(return_value=False)
        with mock.patch.object(dashboard, "_do_connect",
                               side_effect=[({"ok": True}, 200)]) as connect, \
             mock.patch.object(dashboard, "_sched_cancelled", return_value=True), \
             mock.patch.dict(dashboard._state,
                             {"server": {"address": "10.0.0.5", "port": 1}}):
            self.assertTrue(
                dashboard._reconnect_camera_after_drop(cancel_check=manual_abort))
        self.assertEqual(connect.call_count, 1)
        manual_abort.assert_called()

    def test_manual_capture_reconnect_stops_on_its_own_abort(self):
        with mock.patch.object(dashboard, "_do_connect") as connect, \
             mock.patch.object(dashboard, "_sched_cancelled", return_value=False), \
             mock.patch.dict(dashboard._state,
                             {"server": {"address": "10.0.0.5", "port": 1}}):
            self.assertFalse(dashboard._reconnect_camera_after_drop(
                cancel_check=lambda: True))
        connect.assert_not_called()

    def test_manual_expose_passes_its_own_cancel_signal(self):
        import inspect
        src = inspect.getsource(dashboard.api_expose)
        self.assertIn("cancel_check=_expose_cancel.is_set", src)


if __name__ == "__main__":
    unittest.main()
