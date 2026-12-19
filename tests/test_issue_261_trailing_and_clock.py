"""Issue #261: say so when the mount reports tracking but is not.

Starfront 2026-12-10: the Seestar reported tracking: true and steady RA/Dec
while 4-10 s frames showed every star as a streak, and its clock stayed
7-8 s off after node_mount_sync_site_time reported ok.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import numpy as np
from astropy.io import fits

import src.dashboard as dash
from alpaca.client import AlpacaClient, AlpacaError, NOT_IMPLEMENTED
from alpaca.seestar_rpc import SeestarRpcError
from alpaca.telescope import CLOCK_TOLERANCE_S, Telescope, format_utc_iso
from tests.test_issue_203_native_park import FakeSeestarSocket, client, ok


def _mount(follows_utcdate: bool, offset_s: float = -8.0):
    """A fake mount whose clock either takes UTCDate or ignores it."""
    tel = Telescope.__new__(Telescope)
    client = MagicMock(spec=AlpacaClient)
    clock = {"offset": offset_s}

    def _get(attr, **_kw):
        if attr == "utcdate":
            return format_utc_iso(datetime.now(timezone.utc)
                                  + timedelta(seconds=clock["offset"]))
        return {"sitelatitude": 31.36, "sitelongitude": -99.44,
                "siteelevation": 525.0}[attr]

    def _put(action, **kw):
        if action == "utcdate" and follows_utcdate:
            clock["offset"] = 0.0

    client._get.side_effect = _get
    client._put.side_effect = _put
    tel._c = client
    return tel, client


class ClockSyncVerifiedTest(unittest.TestCase):
    def test_stale_local_time_readback_is_rechecked_before_retry(self):
        tel, client = _mount(follows_utcdate=True)
        get = client._get.side_effect
        reads = {"utcdate": 0}

        def stale_once(attr, **kw):
            if attr == "utcdate":
                reads[attr] += 1
                if reads[attr] == 1:
                    return format_utc_iso(datetime.now(timezone.utc)
                                          - timedelta(hours=6, seconds=1))
            return get(attr, **kw)

        client._get.side_effect = stale_once
        with patch("alpaca.telescope.time.sleep"):
            out = tel.sync_site_and_time(31.36, -99.44, 525)
        utc_puts = [c for c in client._put.call_args_list if c.args[0] == "utcdate"]
        self.assertEqual(len(utc_puts), 1)
        self.assertTrue(out["clock_corrected"])

    def test_ignored_time_is_retried_once_and_reported(self):
        tel, client = _mount(follows_utcdate=False)
        out = tel.sync_site_and_time(31.36, -99.44, 525)
        utc_puts = [c for c in client._put.call_args_list if c.args[0] == "utcdate"]
        self.assertEqual(len(utc_puts), 2)
        self.assertTrue(out["ok"])  # every PUT was accepted...
        self.assertFalse(out["clock_corrected"])  # ...but the clock did not move
        self.assertIn("still -8", out["warning"])

    def test_accepted_time_needs_no_retry(self):
        tel, client = _mount(follows_utcdate=True)
        out = tel.sync_site_and_time(31.36, -99.44, 525)
        utc_puts = [c for c in client._put.call_args_list if c.args[0] == "utcdate"]
        self.assertEqual(len(utc_puts), 1)
        self.assertTrue(out["clock_corrected"])
        self.assertNotIn("warning", out)
        self.assertLessEqual(abs(out["clock_offset_s"]), CLOCK_TOLERANCE_S)

    def test_dashboard_keeps_the_warning_and_raises_an_event(self):
        tel, _ = _mount(follows_utcdate=False)
        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_observer_site_from_disk",
                             return_value=(31.36, -99.44, 525.0)), \
                patch.object(dash._telemetry, "event") as event:
            result = dash._sync_mount_site_time("manual")
        self.assertFalse(result["clock_corrected"])
        self.assertFalse(result["ok"])
        self.assertIn("ignored the update", result["warning"])
        self.assertIn("mount_clock_not_corrected",
                      [c.args[0] for c in event.call_args_list])


class NativeClockRecoveryTest(unittest.TestCase):
    def test_manual_endpoint_recovers_clock_through_native_seestar_protocol(self):
        tel, alpaca = _mount(follows_utcdate=False)
        node_time = datetime(2026, 12, 11, 1, 44, 40, tzinfo=timezone.utc)
        native_dt = None
        get = alpaca._get.side_effect

        def read(attr, **kw):
            if attr == "utcdate":
                return format_utc_iso(native_dt or node_time - timedelta(seconds=8))
            return get(attr, **kw)

        def set_time(msg):
            nonlocal native_dt
            params = msg["params"]
            self.assertEqual(params["time_zone"], "UTC")
            native_dt = datetime(params["year"], params["mon"], params["day"],
                                 params["hour"], params["min"], params["sec"],
                                 tzinfo=timezone.utc)
            return [ok(msg)]

        alpaca._get.side_effect = read
        sock = FakeSeestarSocket({"pi_set_time": set_time})
        rpc, _ = client(sock)
        self.assertTrue(dash._attach_seestar_native_park(
            tel, "172.22.6.32", "Seestar Alpaca Telescope", {}))
        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_observer_site_from_disk",
                             return_value=(31.36, -99.44, 525.0)), \
                patch.object(dash._telemetry, "event") as event, \
                patch.object(tel._native, "_session", return_value=rpc), \
                patch("alpaca.seestar_rpc.datetime") as native_clock, \
                patch("alpaca.telescope.datetime") as node_clock:
            native_clock.now.return_value = node_time
            node_clock.now.return_value = node_time
            node_clock.fromisoformat.side_effect = datetime.fromisoformat
            response = dash.app.test_client().post("/api/telescope/site-time/sync")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sock.methods(), ["get_verify_str", "pi_set_time"])
        self.assertTrue(sock.closed)
        self.assertEqual(native_dt, node_time)
        result = response.get_json()
        self.assertTrue(result["ok"])
        self.assertTrue(result["clock_corrected"])
        self.assertEqual(result["clock_offset_s"], 0.0)
        self.assertEqual(result["clock_sync_method"], "seestar_native")
        event.assert_not_called()

    def test_native_clock_is_tried_automatically_but_not_after_alpaca_success(self):
        # An ignored automatic UTCDate update must be recovered too (#261).
        tel, _ = _mount(follows_utcdate=False)
        native = MagicMock()
        tel.set_native_mount(native)
        result = tel.sync_site_and_time(31.36, -99.44, manual=False)
        native.set_utc_time.assert_called_once_with()
        self.assertFalse(result["clock_corrected"])
        self.assertIn("still", result["warning"])
        # When ALPACA already corrected the clock, native control is not used.
        tel, _ = _mount(follows_utcdate=True)
        native = MagicMock()
        tel.set_native_mount(native)
        result = tel.sync_site_and_time(31.36, -99.44, manual=True)
        native.set_utc_time.assert_not_called()
        self.assertTrue(result["clock_corrected"])

    def test_native_ack_is_not_enough_and_failure_is_fail_soft(self):
        for exc in (None, SeestarRpcError("private device error")):
            with self.subTest(exc=exc):
                tel, _ = _mount(follows_utcdate=False)
                native = MagicMock()
                native.set_utc_time.side_effect = exc
                tel.set_native_mount(native)
                result = tel.sync_site_and_time(31.36, -99.44, manual=True)
                native.set_utc_time.assert_called_once_with()
                self.assertFalse(result["ok"])
                self.assertFalse(result["clock_corrected"])
                self.assertNotIn("clock_sync_method", result)
                self.assertIn("still", result["warning"])
                self.assertNotIn("private device error", result["warning"])

    def test_native_recovery_works_when_alpaca_setter_refuses(self):
        tel, alpaca = _mount(follows_utcdate=False)
        put, get = alpaca._put.side_effect, alpaca._get.side_effect
        native = MagicMock()
        tel.set_native_mount(native)

        def refuse_time(attr, **kw):
            if attr == "utcdate":
                raise AlpacaError("Not implemented", NOT_IMPLEMENTED)
            put(attr, **kw)

        def read(attr, **kw):
            if attr == "utcdate" and native.set_utc_time.called:
                return format_utc_iso()
            return get(attr, **kw)

        alpaca._put.side_effect = refuse_time
        alpaca._get.side_effect = read
        result = tel.sync_site_and_time(31.36, -99.44, manual=True)
        self.assertTrue(result["clock_corrected"])
        self.assertTrue(result["ok"])
        self.assertIn("utcdate", result["put_errors"])


def _frame(path, exptime, trailed):
    rng = np.random.default_rng(7)
    data = rng.normal(500, 5, (400, 400)).astype(np.float32)
    yy, xx = np.mgrid[0:400, 0:400]
    for cx, cy in rng.uniform(20, 380, (30, 2)):
        steps = np.linspace(-5, 5, 11) if trailed else [0.0]
        for step in steps:
            data += (3000 / len(steps)) * np.exp(
                -(((xx - cx - step) ** 2) + (yy - cy - step / 2) ** 2) / 4.0)
    hdr = fits.Header()
    hdr["EXPTIME"] = exptime
    hdr["OBJECT"] = "SS Cyg"
    fits.PrimaryHDU(data, header=hdr).writeto(path, overwrite=True)
    return str(path)


class TrailingCheckTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        dash._trail_last_event_mono = None
        with dash._state_lock:
            self._saved = (dash._state["telescope"].get("tracking"),
                           dash._state["telescope"].get("trailing"),
                           dash._state["telescope"].get("site_time"))
            dash._state["telescope"]["tracking"] = True
            dash._state["telescope"]["site_time"] = {"clock_offset_s": -8.04}

    def tearDown(self):
        with dash._state_lock:
            (dash._state["telescope"]["tracking"],
             dash._state["telescope"]["trailing"],
             dash._state["telescope"]["site_time"]) = self._saved
        self.tmp.cleanup()

    def path(self, name):
        return f"{self.tmp.name}/{name}"

    def test_trailed_frame_while_tracking_is_reported(self):
        frame = _frame(self.path("a.fits"), 4.0, trailed=True)
        with patch.object(dash._telemetry, "event") as event:
            out = dash._check_frame_trailing(frame)
        self.assertTrue(out["trailed"])
        self.assertIn("not actually tracking", out["message"])
        self.assertIn("-8.0 s off", out["message"])
        self.assertEqual(dash._state["telescope"]["trailing"]["file"], "a.fits")
        self.assertEqual(event.call_args.args[0], "stars_trailing_while_tracking")

    def test_round_frame_is_recorded_as_fine(self):
        frame = _frame(self.path("b.fits"), 4.0, trailed=False)
        with patch.object(dash._telemetry, "event") as event:
            out = dash._check_frame_trailing(frame)
        self.assertFalse(out["trailed"])
        self.assertNotIn("message", out)
        event.assert_not_called()

    def test_short_exposures_are_not_judged(self):
        frame = _frame(self.path("c.fits"), 1.0, trailed=True)
        self.assertIsNone(dash._check_frame_trailing(frame))

    def test_event_is_rate_limited(self):
        frame = _frame(self.path("d.fits"), 4.0, trailed=True)
        with patch.object(dash._telemetry, "event") as event:
            dash._check_frame_trailing(frame)
            dash._check_frame_trailing(frame)
        self.assertEqual(event.call_count, 1)

    def test_first_event_is_sent_soon_after_boot(self):
        # time.monotonic() is near zero on a freshly booted node or CI runner;
        # the first warning must not wait out the rate-limit interval.
        frame = _frame(self.path("e.fits"), 4.0, trailed=True)
        with patch.object(dash.time, "monotonic", return_value=5.0), \
                patch.object(dash._telemetry, "event") as event:
            dash._check_frame_trailing(frame)
        self.assertEqual(event.call_count, 1)

    def test_unreadable_file_never_raises(self):
        self.assertIsNone(dash._check_frame_trailing(self.path("missing.fits")))

    def test_trailed_frame_requests_mount_clock_resync(self):
        frame = _frame(self.path("g.fits"), 4.0, trailed=True)
        with patch.object(dash, "_tel", object()), \
                patch.object(dash, "_sync_mount_site_time") as sync, \
                patch.object(dash._telemetry, "event"):
            out = dash._check_frame_trailing(frame)
        self.assertTrue(out["trailed"])
        sync.assert_called_once_with("stars_trailing")


class TrackingSampledAtCaptureTest(unittest.TestCase):
    """Codex P2 on #318: a photometry backlog must not read tracking late."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        dash._trail_last_event_mono = None
        with dash._frame_tracking_lock:
            dash._frame_tracking_at_capture.clear()
        with dash._state_lock:
            self._saved = (dash._state["telescope"].get("tracking"),
                           dash._state["telescope"].get("trailing"),
                           dash._state["telescope"].get("site_time"))
            dash._state["telescope"]["site_time"] = {}

    def tearDown(self):
        with dash._frame_tracking_lock:
            dash._frame_tracking_at_capture.clear()
        with dash._state_lock:
            (dash._state["telescope"]["tracking"],
             dash._state["telescope"]["trailing"],
             dash._state["telescope"]["site_time"]) = self._saved
        self.tmp.cleanup()

    def _set_tracking(self, value):
        with dash._state_lock:
            dash._state["telescope"]["tracking"] = value

    def test_trailed_frame_captured_while_tracking_still_warns_after_park(self):
        frame = _frame(f"{self.tmp.name}/a.fits", 4.0, trailed=True)
        self._set_tracking(True)
        dash._record_frame_tracking(frame)  # captured / enqueued while tracking
        self._set_tracking(False)           # mount parks before backlog arrives
        with patch.object(dash._telemetry, "event") as event:
            out = dash._check_frame_trailing(frame)
        self.assertTrue(out["tracking_reported"])
        self.assertIn("not actually tracking", out["message"])
        self.assertEqual(event.call_args.args[0], "stars_trailing_while_tracking")

    def test_trailed_frame_captured_while_not_tracking_stays_quiet_after_tracking_on(self):
        frame = _frame(f"{self.tmp.name}/b.fits", 4.0, trailed=True)
        self._set_tracking(False)
        dash._record_frame_tracking(frame)  # earlier non-tracking exposure
        self._set_tracking(True)            # tracking enabled before it is processed
        with patch.object(dash._telemetry, "event") as event:
            out = dash._check_frame_trailing(frame)
        self.assertFalse(out["tracking_reported"])
        self.assertTrue(out["trailed"])
        self.assertNotIn("message", out)
        event.assert_not_called()

    def test_each_backlogged_frame_keeps_its_own_state(self):
        tracked = _frame(f"{self.tmp.name}/c1.fits", 4.0, trailed=True)
        untracked = _frame(f"{self.tmp.name}/c2.fits", 4.0, trailed=True)
        self._set_tracking(True)
        dash._record_frame_tracking(tracked)
        self._set_tracking(False)
        dash._record_frame_tracking(untracked)
        self._set_tracking(None)            # unrelated state at processing time
        with patch.object(dash._telemetry, "event"):
            first = dash._check_frame_trailing(untracked)
            second = dash._check_frame_trailing(tracked)
        self.assertFalse(first["tracking_reported"])
        self.assertTrue(second["tracking_reported"])

    def test_re_enqueue_keeps_the_state_at_capture(self):
        frame = _frame(f"{self.tmp.name}/d.fits", 4.0, trailed=True)
        self._set_tracking(True)
        dash._record_frame_tracking(frame)
        self._set_tracking(False)
        dash._record_frame_tracking(frame)  # retry / merge must not overwrite
        key = dash._frame_tracking_key(frame)
        self.assertIs(dash._frame_tracking_at_capture[key], True)

    def test_enqueue_samples_tracking_through_the_real_queue(self):
        frame = _frame(f"{self.tmp.name}/e.fits", 4.0, trailed=True)
        self._set_tracking(True)
        with patch.object(dash, "_phot_queue", dash._PhotometryQueue(maxsize=8)), \
                patch.object(dash, "_is_previous_night_fits", return_value=False), \
                patch.object(dash, "_notify_commissioning_fits"), \
                patch.object(dash, "_purge_stale_photometry_jobs"), \
                patch.object(dash, "_sync_phot_queue_state"):
            self.assertEqual(dash._enqueue_photometry(frame), "queued")
            self._set_tracking(False)       # backlog drains after the mount parked
            with patch.object(dash._telemetry, "event"):
                out = dash._check_frame_trailing(frame)
        self.assertTrue(out["tracking_reported"])
        self.assertIn("message", out)

    def test_frame_without_a_snapshot_falls_back_to_live_state(self):
        frame = _frame(f"{self.tmp.name}/f.fits", 4.0, trailed=True)
        self._set_tracking(True)
        with patch.object(dash._telemetry, "event"):
            out = dash._check_frame_trailing(frame)
        self.assertTrue(out["tracking_reported"])

    def test_snapshot_store_is_bounded(self):
        self._set_tracking(True)
        for i in range(dash._FRAME_TRACKING_MAX + 20):
            dash._record_frame_tracking(f"{self.tmp.name}/n{i}.fits")
        self.assertEqual(len(dash._frame_tracking_at_capture),
                         dash._FRAME_TRACKING_MAX)


if __name__ == "__main__":
    unittest.main()
