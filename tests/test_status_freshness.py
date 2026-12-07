"""Issue #208: telescope status timestamps, slew-start flag, fresh=true."""

import unittest
from unittest import mock

from src import dashboard as d


class StatusFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.client = d.app.test_client()
        with d._state_lock:
            self._saved = dict(d._state["telescope"])
        pass

    def tearDown(self):
        with d._state_lock:
            d._state["telescope"].clear()
            d._state["telescope"].update(self._saved)
        pass

    def test_status_has_updated_at_and_age(self):
        with d._state_lock:
            d._state["telescope"]["updated_at"] = d._utc_now_iso()
        tel = self.client.get("/api/status").get_json()["telescope"]
        self.assertIn("updated_at", tel)
        self.assertGreaterEqual(tel["age_s"], 0.0)

    def test_age_none_when_never_read(self):
        with d._state_lock:
            d._state["telescope"]["updated_at"] = None
        tel = self.client.get("/api/status").get_json()["telescope"]
        self.assertIsNone(tel["age_s"])

    def test_mark_slew_started_sets_slewing(self):
        with d._state_lock:
            d._state["telescope"]["slewing"] = False
        d._mark_slew_started()
        with d._state_lock:
            self.assertTrue(d._state["telescope"]["slewing"])

    def test_slew_start_keeps_updated_at(self):
        with d._state_lock:
            d._state["telescope"]["updated_at"] = "2020-01-01T00:00:00+00:00"
        d._mark_slew_started()
        with d._state_lock:
            self.assertEqual(d._state["telescope"]["updated_at"],
                             "2020-01-01T00:00:00+00:00")

    def test_read_predating_slew_cannot_clear_slewing(self):
        tel = mock.Mock()
        tel.ra.return_value = 1.0
        tel.dec.return_value = 1.0
        tel.is_parked.return_value = False
        tel.is_tracking.return_value = False

        def slewing_read():
            d._mark_slew_started()  # slew accepted while this read is in flight
            return False
        tel.is_slewing.side_effect = slewing_read
        with d._state_lock:
            d._state["telescope"]["enabled"] = True
        with mock.patch.object(d, "_tel", tel):
            out = self.client.get("/api/status?fresh=true").get_json()["telescope"]
        self.assertTrue(out["slewing"])

    def test_fresh_reads_device(self):
        tel = mock.Mock()
        tel.ra.return_value = 5.5
        tel.dec.return_value = -10.0
        tel.is_slewing.return_value = True
        tel.is_parked.return_value = False
        tel.is_tracking.return_value = False
        with d._state_lock:
            d._state["telescope"].update(enabled=True, slewing=False, ra=1.0)
        with mock.patch.object(d, "_tel", tel):
            out = self.client.get("/api/status?fresh=true").get_json()["telescope"]
        self.assertEqual(out["ra"], 5.5)
        self.assertTrue(out["slewing"])

    def test_fresh_failure_serves_cache(self):
        tel = mock.Mock()
        tel.ra.side_effect = RuntimeError("boom")
        with d._state_lock:
            d._state["telescope"].update(enabled=True, ra=1.0)
        with mock.patch.object(d, "_tel", tel):
            out = self.client.get("/api/status?fresh=1").get_json()["telescope"]
        self.assertEqual(out["ra"], 1.0)


if __name__ == "__main__":
    unittest.main()
