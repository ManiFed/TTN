"""Issue #203: POST /api/telescope/park reports what the park actually did."""
import threading
import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash


class ParkRouteReplyTests(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()
        self.tel = MagicMock()
        self.tel.last_park_detail = None
        self.tel.is_parked.return_value = False
        patcher = patch.object(dash, "_tel", self.tel)
        patcher.start()
        self.addCleanup(patcher.stop)

    def park(self):
        return self.client.post("/api/telescope/park")

    def test_parked(self):
        self.tel.park.return_value = "parked"
        self.tel.is_parked.return_value = True
        reply = self.park()
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.get_json(),
                         {"ok": True, "result": "parked", "parked": True})

    def test_tracking_stopped(self):
        self.tel.park.return_value = "tracking_stopped"
        reply = self.park()
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.get_json(),
                         {"ok": True, "result": "tracking_stopped",
                          "parked": False})

    def test_failure_is_http_500(self):
        self.tel.park.side_effect = RuntimeError("mount jammed")
        reply = self.park()
        self.assertEqual(reply.status_code, 500)
        self.assertEqual(reply.get_json(),
                         {"ok": False, "result": "failed",
                          "error": "mount jammed"})

    def test_pending_when_park_outlasts_the_wait(self):
        release = threading.Event()
        self.tel.park.side_effect = lambda: release.wait(10) and "parked"
        try:
            with patch.object(dash, "_PARK_REPLY_WAIT_S", 0.05):
                reply = self.park()
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.get_json(),
                             {"ok": True, "result": "pending",
                              "parked": None})
        finally:
            release.set()
            for thread in threading.enumerate():
                if thread.name == "tel-park":
                    thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
