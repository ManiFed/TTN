"""Issue #272: node_expose returned before the FITS was written.

Starfront 2026-12-10: a 10 s node_expose came back with
``fits_written: null`` / "still not finished", and a 2 s exposure took about
two minutes. The tool waited only exposure + 60 s (no allowance for readout
or download), gave up on one slow status read, and left no way to collect
the result. The node now names the step an exposure is on, node_expose
allows for readout, and node_exposure_result collects a pending one.
"""

import inspect
import json
import time
import unittest
from unittest.mock import MagicMock, patch

from telescope_mcp.client import AgentClient
from telescope_mcp.local_server import build_server as build_local


def call(server, name, args=None):
    import asyncio
    from mcp.server.mcpserver.exceptions import ToolError
    try:
        result = asyncio.run(server.call_tool(name, args or {}))
    except ToolError as exc:
        return False, str(exc)
    text = "".join(getattr(c, "text", "") for c in getattr(result, "content", []))
    failed = getattr(result, "is_error", None)
    if failed is None:
        failed = getattr(result, "isError", False)
    return not failed, text


def _status(last):
    return {"camera": {"last_exposure": last}}


class _Clock:
    """A fake monotonic clock that advances one second per sleep."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class NodeExposeWaitTest(unittest.TestCase):
    def setUp(self):
        self.agent = MagicMock(spec=AgentClient)
        self.agent.post.return_value = {
            "ok": True, "request_id": "abc123", "readout_timeout": 45.0}
        self.server = build_local(self.agent, with_cloud=False)
        self.clock = _Clock()
        p = patch("telescope_mcp.tools.hardware.time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        self.env = patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _expose(self, seconds=2.0):
        ok, text = call(self.server, "node_expose", {"seconds": seconds})
        self.assertTrue(ok, text)
        return json.loads(text)

    def test_waits_past_exposure_plus_60s_for_a_slow_readout(self):
        """A 2 s frame done after ~100 s (old limit 62 s) is still collected."""
        def get(path, *a, **k):
            if self.clock.t < 100:
                return _status({"request_id": "abc123", "done": False,
                                "phase": "downloading"})
            return _status({"request_id": "abc123", "done": True,
                            "fits_written": ["fits_export/x.fits"],
                            "error": None, "elapsed_s": 100.0})
        self.agent.get.side_effect = get
        r = self._expose()
        self.assertTrue(r["done"])
        self.assertEqual(r["fits_written"], ["fits_export/x.fits"])

    def test_a_failed_status_read_does_not_end_the_wait(self):
        calls = {"n": 0}

        def get(path, *a, **k):
            calls["n"] += 1
            if calls["n"] < 4:
                raise TimeoutError("node status timed out")
            return _status({"request_id": "abc123", "done": True,
                            "fits_written": ["fits_export/y.fits"],
                            "error": None})
        self.agent.get.side_effect = get
        r = self._expose()
        self.assertEqual(r["fits_written"], ["fits_export/y.fits"])

    def test_timeout_returns_request_id_and_the_step_it_is_on(self):
        self.agent.get.return_value = _status(
            {"request_id": "abc123", "done": False,
             "phase": "waiting_for_camera", "elapsed_s": 140.0})
        r = self._expose()
        self.assertFalse(r["done"])
        self.assertEqual(r["request_id"], "abc123")
        self.assertEqual(r["phase"], "waiting_for_camera")
        self.assertIn("node_exposure_result", r["error"])

    def test_long_runs_return_at_once_with_how_to_collect(self):
        r = self._expose(seconds=120.0)
        self.assertFalse(r["done"])
        self.assertIn("node_exposure_result('abc123')", r["next"])
        self.agent.get.assert_not_called()


class NodeExposureResultTest(unittest.TestCase):
    def setUp(self):
        self.agent = MagicMock(spec=AgentClient)
        self.server = build_local(self.agent, with_cloud=False)

    def _result(self, req="abc123"):
        ok, text = call(self.server, "node_exposure_result",
                        {"request_id": req})
        self.assertTrue(ok, text)
        return json.loads(text)

    def test_done(self):
        self.agent.get.return_value = _status(
            {"request_id": "abc123", "done": True,
             "fits_written": ["fits_export/z.fits"], "error": None})
        r = self._result()
        self.assertTrue(r["done"])
        self.assertEqual(r["fits_written"], ["fits_export/z.fits"])

    def test_pending_names_the_step(self):
        self.agent.get.return_value = _status(
            {"request_id": "abc123", "done": False, "phase": "reconnecting_camera",
             "retry_reason": "read timed out", "elapsed_s": 75.0})
        r = self._result()
        self.assertFalse(r["done"])
        self.assertEqual(r["phase"], "reconnecting_camera")
        self.assertEqual(r["retry_reason"], "read timed out")

    def test_replaced_by_a_later_exposure(self):
        self.agent.get.return_value = _status(
            {"request_id": "zzz999", "done": True, "fits_written": []})
        r = self._result()
        self.assertIsNone(r["done"])
        self.assertIn("replaced", r["error"])

    def test_status_read_fails(self):
        self.agent.get.side_effect = TimeoutError("timed out")
        r = self._result()
        self.assertIsNone(r["done"])

    def test_is_read_only_in_production(self):
        self.agent.get.return_value = _status(
            {"request_id": "abc123", "done": True, "fits_written": []})
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "production"},
                        clear=True):
            r = self._result()
        self.assertTrue(r["done"])
        self.agent.post.assert_not_called()


class NodePhaseTest(unittest.TestCase):
    """The node names each step of a manual exposure (needs the dashboard)."""

    def setUp(self):
        try:
            import src.dashboard as dash
        except Exception as exc:  # pragma: no cover - CI has Flask
            self.skipTest(f"dashboard not importable: {exc}")
        self.dash = dash

    def test_set_expose_phase_updates_only_the_matching_request(self):
        dash = self.dash
        with dash._state_lock:
            prev = dash._state["camera"].get("last_exposure")
            dash._state["camera"]["last_exposure"] = {
                "request_id": "r1", "done": False,
                "started_ts": time.time() - 5.0}
        try:
            dash._set_expose_phase("r1", "downloading")
            dash._set_expose_phase("other", "exposing")
            last = dash._state["camera"]["last_exposure"]
            self.assertEqual(last["phase"], "downloading")
            self.assertGreater(last["elapsed_s"], 0)
            with dash._state_lock:
                last["done"] = True
            dash._set_expose_phase("r1", "exposing")
            self.assertEqual(last["phase"], "downloading")
        finally:
            with dash._state_lock:
                dash._state["camera"]["last_exposure"] = prev

    def test_expose_worker_records_each_step(self):
        src = inspect.getsource(self.dash.api_expose)
        for phase in ("waiting_for_mount", "waiting_for_camera", "exposing",
                      "downloading", "retrying", "reconnecting_camera"):
            self.assertIn(f'"{phase}"', src)


if __name__ == "__main__":
    unittest.main()
