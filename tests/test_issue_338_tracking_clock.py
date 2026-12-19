"""Issue #338: turning tracking on must not knock the Seestar clock ~12 h off.

Starfront 2026-12-17/18: re-sending node_set_tracking(true) rewrote UTCDate and
left the mount 43201 s behind.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import src.dashboard as dash
from alpaca.telescope import format_utc_iso
from tests.test_issue_261_trailing_and_clock import _mount

SITE = (31.36, -99.44, 525.0)


def _puts(client):
    return [c.args[0] for c in client._put.call_args_list]


class GoodClockIsNotRewrittenTest(unittest.TestCase):
    def test_driver_skips_time_write_but_still_sends_site(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                tel, client = _mount(follows_utcdate=True, offset_s=-0.5)
                out = tel.sync_site_and_time(*SITE, manual=manual)
                self.assertNotIn("utcdate", _puts(client))
                self.assertIn("sitelatitude", _puts(client))
                self.assertTrue(out["ok"])
                self.assertTrue(out["clock_corrected"])


class ClockReadsAroundTheWriteTest(unittest.TestCase):
    """The write is conditional, so a misleading read must not decide it (#345)."""

    def _sync(self, offset_s, bad_reads):
        """Sync a mount whose numbered utcdate reads come back 6 h behind."""
        tel, client = _mount(follows_utcdate=True, offset_s=offset_s)
        get = client._get.side_effect
        count = [0]

        def read(attr, **kw):
            if attr == "utcdate":
                count[0] += 1
                if count[0] in bad_reads:
                    return format_utc_iso(datetime.now(timezone.utc)
                                          - timedelta(hours=6, seconds=1))
            return get(attr, **kw)

        client._get.side_effect = read
        with patch("alpaca.telescope.time.sleep"):
            out = tel.sync_site_and_time(*SITE)
        return out, _puts(client).count("utcdate")

    def test_one_stale_read_does_not_rewrite_a_good_clock(self):
        out, writes = self._sync(-0.5, {1})
        self.assertEqual(writes, 0)
        self.assertTrue(out["clock_corrected"])

    def test_clock_knocked_during_the_sync_is_written(self):
        # Good before the site PUTs, then off on both read-backs.
        out, writes = self._sync(-0.5, {2, 3})
        self.assertEqual(writes, 1)
        self.assertTrue(out["clock_corrected"])

    def test_stale_read_after_the_retry_is_rechecked(self):
        # Before-write reads, both read-backs, then the first read after retry.
        out, writes = self._sync(-8.0, {3, 4, 5})
        self.assertEqual(writes, 2)
        self.assertTrue(out["clock_corrected"])
        self.assertNotIn("warning", out)


class TrackingRouteTest(unittest.TestCase):
    def _post(self, tel, site=SITE):
        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_observer_site_from_disk", return_value=site), \
                patch.object(tel, "is_slewing", return_value=False), \
                patch.object(dash._telemetry, "event"):
            response = dash.app.test_client().post(
                "/api/telescope/tracking", json={"enabled": True})
        with dash._state_lock:
            dash._state["telescope"]["site_time"] = None
        return response.get_json()

    def test_correct_clock_and_site_writes_only_tracking(self):
        tel, client = _mount(follows_utcdate=True, offset_s=-0.5)
        self.assertEqual(self._post(tel), {"ok": True})
        self.assertEqual(_puts(client), ["tracking"])

    def test_differing_site_does_not_rewrite_good_clock(self):
        tel, client = _mount(follows_utcdate=True, offset_s=-0.5)
        self.assertEqual(self._post(tel, (40.0, -74.0, 10.0)), {"ok": True})
        self.assertNotIn("utcdate", _puts(client))

    def test_uncorrectable_clock_is_reported(self):
        tel, _ = _mount(follows_utcdate=False, offset_s=-43201.0)
        body = self._post(tel)
        self.assertTrue(body["ok"])
        self.assertFalse(body["clock_corrected"])
        self.assertLess(body["clock_offset_s"], -43000)
        self.assertIn("warning", body)


if __name__ == "__main__":
    unittest.main()
