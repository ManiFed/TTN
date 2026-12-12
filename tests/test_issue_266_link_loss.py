"""Issue #266: a lost telescope/camera link is one clear status, a live stack
waits for it, and /api/fits/list stays responsive.

Starfront 2026-12-10: the node's link to the Seestar timed out for several
minutes during a stack. Only log lines said so, the stack kept capturing
frames that failed, and node_fits_list timed out while the Seestar's network
share hung.
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import src.dashboard as dash


class LinkStatusTest(unittest.TestCase):
    def setUp(self):
        dash._link_lost.clear()
        dash._link_lost_since.clear()
        self.addCleanup(dash._link_lost.clear)
        self.addCleanup(dash._link_lost_since.clear)

    def test_healthy(self):
        st = dash._link_status()
        self.assertTrue(st["ok"])
        self.assertEqual(st["lost"], [])
        self.assertNotIn("message", st)

    def test_lost_link_is_one_status_with_a_message(self):
        with patch.object(dash._telemetry, "event") as ev:
            dash._mark_link_lost("telescope")
            dash._mark_link_lost("telescope")  # a second failed poll
            dash._mark_link_lost("camera")
        self.assertEqual(ev.call_count, 2)  # one event per device outage
        dash._link_lost_since["telescope"] = time.time() - 125
        st = dash._link_status()
        self.assertFalse(st["ok"])
        self.assertEqual(st["lost"], ["camera", "telescope"])
        self.assertGreaterEqual(st["down_s"], 124)
        self.assertIn("camera and telescope", st["message"])

    def test_restored_link_clears_and_reports_downtime(self):
        dash._mark_link_lost("camera")
        dash._link_lost_since["camera"] = time.time() - 30
        with patch.object(dash._telemetry, "event") as ev:
            dash._mark_link_ok("camera")
            dash._mark_link_ok("camera")  # already fine: no second event
        self.assertEqual(ev.call_count, 1)
        self.assertEqual(ev.call_args.args[0], "link_restored")
        self.assertGreaterEqual(ev.call_args.kwargs["detail"]["down_s"], 29)
        self.assertTrue(dash._link_status()["ok"])

    def test_api_status_carries_the_link_block(self):
        dash._mark_link_lost("telescope")
        body = dash.app.test_client().get("/api/status").get_json()
        self.assertIn("link", body)
        self.assertFalse(body["link"]["ok"])


class StackWaitsForLinkTest(unittest.TestCase):
    def setUp(self):
        dash._link_lost.clear()
        self.addCleanup(dash._link_lost.clear)
        patches = [
            patch.dict(dash._stack_state, {"running": True, "cancelled": False,
                                           "status": "running",
                                           "waiting_on": None}),
            patch.object(dash, "_manual_disconnect", False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_no_wait_when_link_ok(self):
        self.assertTrue(dash._stack_wait_for_link(lambda: False))

    def test_pauses_then_resumes_when_link_returns(self):
        dash._link_lost.add("camera")
        seen = {}

        def restore():
            time.sleep(0.3)
            seen["status"] = dash._stack_state["status"]
            seen["waiting_on"] = dash._stack_state["waiting_on"]
            dash._link_lost.clear()

        t = threading.Thread(target=restore)
        t.start()
        ok = dash._stack_wait_for_link(lambda: False)
        t.join()
        self.assertTrue(ok)
        self.assertEqual(seen["status"], "waiting_for_link")
        self.assertIn("camera", seen["waiting_on"])
        self.assertEqual(dash._stack_state["status"], "running")

    def test_gives_up_after_the_wait(self):
        dash._link_lost.add("telescope")
        with patch.object(dash, "_STACK_LINK_WAIT_S", 0.2):
            self.assertFalse(dash._stack_wait_for_link(lambda: False))

    def test_science_capture_keeps_waiting_past_one_expiry(self):
        """The imaging controller never notices a dead worker, so the worker
        must not give up on the link while the block is still running."""
        waits = iter([False, False, True])
        with patch.object(dash, "_stack_wait_for_link",
                          side_effect=lambda c: next(waits)) as w:
            self.assertTrue(dash._stack_hold_for_link(lambda: False, True))
        self.assertEqual(w.call_count, 3)

    def test_science_capture_wait_ends_on_cancel(self):
        cancelled = {"v": False}

        def expire(_c):
            cancelled["v"] = True  # controller stops the block
            return False

        with patch.object(dash, "_stack_wait_for_link", side_effect=expire):
            self.assertFalse(dash._stack_hold_for_link(
                lambda: cancelled["v"], True))

    def test_preview_stack_still_gives_up_after_one_wait(self):
        with patch.object(dash, "_stack_wait_for_link",
                          return_value=False) as w:
            self.assertFalse(dash._stack_hold_for_link(lambda: False, False))
        self.assertEqual(w.call_count, 1)

    def test_cancel_ends_the_wait(self):
        dash._link_lost.add("telescope")
        self.assertFalse(dash._stack_wait_for_link(lambda: True))

    def test_capture_failure_during_outage_does_not_count(self):
        src = __import__("inspect").getsource(dash._run_stacking_bg)
        self.assertIn("_stack_hold_for_link", src)
        self.assertIn("if not _link_lost:", src)


class FitsListStaysResponsiveTest(unittest.TestCase):
    def test_hung_share_is_skipped_not_waited_on(self, ):
        release = threading.Event()
        self.addCleanup(release.set)

        def hung_walk(root, source, export_dir):
            if source == "image_watcher":
                release.wait(30)
            return []

        with patch.object(dash, "_walk_fits_root", side_effect=hung_walk), \
                patch.object(dash, "_FITS_SHARE_TIMEOUT_S", 0.3), \
                patch.dict(dash._state["image_watcher"],
                           {"watch_path": "/Volumes/EMMC Images/MyWorks"}):
            t0 = time.monotonic()
            body = dash.app.test_client().get("/api/fits/list").get_json()
            first = time.monotonic() - t0
            # A second request does not pile up another stuck read.
            t0 = time.monotonic()
            body2 = dash.app.test_client().get("/api/fits/list").get_json()
            second = time.monotonic() - t0
        self.assertLess(first, 3.0)
        self.assertLess(second, 1.0)
        self.assertEqual(body["skipped"][0]["source"], "image_watcher")
        self.assertIn("earlier read", body2["skipped"][0]["reason"])

    def test_bounded_io_returns_result(self):
        self.assertEqual(dash._bounded_io("t:ok", lambda: 42, 1.0), (42, None))

    def test_overlapping_request_waits_for_an_active_read(self):
        """A read still in flight is shared, not reported as a timeout."""
        started = threading.Event()
        calls = []

        def slow():
            calls.append(1)
            started.set()
            time.sleep(0.3)
            return "headers"

        results = {}

        def first():
            results["a"] = dash._bounded_io("t:overlap", slow, 2.0)

        th = threading.Thread(target=first)
        th.start()
        self.assertTrue(started.wait(1.0))
        results["b"] = dash._bounded_io("t:overlap", slow, 2.0)
        th.join()
        self.assertEqual(results["a"], ("headers", None))
        self.assertEqual(results["b"], ("headers", None))
        self.assertEqual(len(calls), 1)  # one read, shared

    def test_abandoned_read_is_skipped_immediately(self):
        release = threading.Event()
        self.addCleanup(release.set)
        _r, why = dash._bounded_io("t:dead", lambda: release.wait(30), 0.1)
        self.assertIn("did not answer", why)
        t0 = time.monotonic()
        _r, why = dash._bounded_io("t:dead", lambda: 1, 2.0)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertIn("earlier read", why)

    def test_overlapping_reads_of_different_files_keep_their_own_results(self):
        """Codex P2 on #312: same directory, different files, no mix-up."""
        started = threading.Event()

        def slow_a():
            started.set()
            time.sleep(0.3)
            return "A"

        results = {}

        def first():
            results["a"] = dash._bounded_io("t:dir/a.fit", slow_a, 2.0,
                                            group="t:dir")

        th = threading.Thread(target=first)
        th.start()
        self.assertTrue(started.wait(1.0))
        results["b"] = dash._bounded_io("t:dir/b.fit", lambda: "B", 2.0,
                                        group="t:dir")
        th.join()
        self.assertEqual(results["a"], ("A", None))
        self.assertEqual(results["b"], ("B", None))

    def test_stall_in_a_group_refuses_other_reads_in_it(self):
        release = threading.Event()
        self.addCleanup(release.set)
        _r, why = dash._bounded_io("t:g/a.fit", lambda: release.wait(30), 0.1,
                                   group="t:g")
        self.assertIn("did not answer", why)
        t0 = time.monotonic()
        _r, why = dash._bounded_io("t:g/b.fit", lambda: 1, 2.0, group="t:g")
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertIn("earlier read", why)
        # A different group is unaffected.
        self.assertEqual(dash._bounded_io("t:h/a.fit", lambda: 2, 1.0,
                                          group="t:h"), (2, None))
        # Once the stuck read finishes, the group reads again.
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            got = dash._bounded_io("t:g/b.fit", lambda: 3, 1.0, group="t:g")
            if got == (3, None):
                break
            time.sleep(0.05)
        self.assertEqual(got, (3, None))

    def test_header_stall_stops_further_share_header_reads(self):
        """One header timeout ends share header work for the request."""
        release = threading.Event()
        self.addCleanup(release.set)
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        entries = []
        for i in range(5):
            d = os.path.join(base, f"dir{i}")
            os.makedirs(d)
            f = os.path.join(d, "a.fit")
            open(f, "wb").write(b"x")
            st = os.stat(f)
            entries.append((st.st_mtime + i, f, f"dir{i}", "image_watcher", st,
                            os.path.realpath(f)))
        reads = []

        def stalled_header(path, stat):
            reads.append(path)
            release.wait(30)
            return "", ""

        with patch.object(dash, "_walk_fits_root", return_value=entries), \
                patch.object(dash, "_fits_header_info",
                             side_effect=stalled_header), \
                patch.object(dash, "_FITS_SHARE_TIMEOUT_S", 0.3), \
                patch.dict(dash._state["image_watcher"], {"watch_path": base}):
            t0 = time.monotonic()
            body = dash.app.test_client().get("/api/fits/list").get_json()
            elapsed = time.monotonic() - t0
        self.assertEqual(len(reads), 1)  # not one worker per directory
        self.assertLess(elapsed, 1.0)  # one budget, not 5 x 0.3 s
        self.assertEqual(body["count"], 5)
        self.assertTrue(all(f.get("header_skipped") for f in body["files"]))
        self.assertEqual(sum("header reads stopped" in s["reason"]
                             for s in body["skipped"]), 1)


if __name__ == "__main__":
    unittest.main()
