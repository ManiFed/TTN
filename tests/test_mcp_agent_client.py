#!/usr/bin/env python3
"""What a member reads when the node on their computer does not answer.

Issue #267: every `node_slew` failed for hours with

    Could not reach the node software on this computer (/api/slew).

while `node_safety`, `node_status` and `node_events` answered, and the node log
showed no slew at all. Three separate questions were hidden in one sentence:

  * did this chat fail to reach 127.0.0.1:5173, or did the node answer "no"?
  * if it could not reach it, is the node running at all?
  * did the command arrive anyway?

A refusal must carry the HTTP status and body; a transport failure must carry
the OS reason and a read probe; and the read path must fail the same way the
write path does. These tests hold all three, offline: every Session is a
scripted stand-in, so nothing here touches the node or the network.

Run with:  python3 -m pytest tests/test_mcp_agent_client.py
"""

import unittest
from unittest.mock import patch

import requests

from telescope_mcp.client import AgentClient, ApiError


class _Response:
    """The few response attributes the client reads."""

    def __init__(self, status=200, text="{}", content=b"", headers=None):
        self.status_code = status
        self.text = text
        self.content = content
        self.headers = headers or {"Content-Type": "application/json"}


class _Session:
    """A scripted stand-in for requests.Session.

    Each entry is either an exception to raise or a response to return. The
    client makes one session per connection pool, so the second script list is
    what the status probe sees.
    """

    def __init__(self, script):
        self.script = list(script)
        self.headers = {}
        self.closed = False
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return self._next()

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))
        self.get_kwargs = kwargs
        return self._next()

    def close(self):
        self.closed = True

    def _next(self):
        if not self.script:
            raise AssertionError(f"unscripted request; calls so far: {self.calls}")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _Cause(Exception):
    """Stands in for urllib3's innermost error, which carries the OS reason."""


def refused(detail="Failed to establish a new connection: [Errno 61] Connection refused"):
    """The shape requests raises: ConnectionError wrapping an inner cause."""
    return requests.ConnectionError(_Cause(detail))


class _ScriptedClient(unittest.TestCase):
    """Builds an AgentClient whose sessions run a script, with no real sockets."""

    BASE = "http://127.0.0.1:5173"

    def setUp(self):
        self.sessions = []
        self.scripts = []
        patcher = patch("telescope_mcp.client.requests.Session",
                        side_effect=self._factory)
        patcher.start()
        # Held for the whole test: the probe creates a session too, and a real
        # one would reach the node on this computer.
        self.addCleanup(patcher.stop)

    def _factory(self):
        session = _Session(self.scripts.pop(0) if self.scripts else [])
        self.sessions.append(session)
        return session

    def make(self, *scripts) -> AgentClient:
        self.scripts = list(scripts)
        return AgentClient(base=self.BASE, client_id="test")

    def failed(self, agent, call) -> ApiError:
        with self.assertRaises(ApiError) as ctx:
            call(agent)
        return ctx.exception


class TransportTest(_ScriptedClient):
    """A lost answer must say where, why, and whether the node is up."""

    def test_an_unreachable_node_names_the_address_the_reason_and_the_probe(self):
        agent = self.make([refused()], [refused()])
        exc = self.failed(agent, lambda a: a.post("/api/slew",
                                                  {"ra": 5.5, "dec": 22.0}))
        text = exc.message
        self.assertEqual(exc.status, 0)
        self.assertIn(self.BASE, text,
                      "the member needs the address this chat could not reach")
        self.assertIn("/api/slew", text)
        self.assertIn("[Errno 61] Connection refused", text,
                      "the OS reason is the only evidence of why it failed")
        self.assertIn("/api/status", text,
                      "the probe result must be in the message, or it is a guess")
        self.assertIn("cannot confirm the node software is reachable", text)

    def test_the_read_probe_failing_says_the_node_is_down_not_busy(self):
        agent = self.make([refused()], [requests.Timeout("slow")])
        exc = self.failed(agent, lambda a: a.get("/api/status"))
        self.assertIn("no answer within 5s", exc.message)

    def test_a_probe_answered_with_an_error_does_not_report_a_healthy_node(self):
        """A gateway's 502 means the node is not confirmed up, not that it is."""
        for script, expected in (
                ([_Response(502, "<html><h1>Bad gateway</h1></html>")], "HTTP 502"),
                ([_Response(503, '{"error": "node is starting"}')],
                 "HTTP 503: node is starting")):
            agent = self.make([refused()], script)
            exc = self.failed(agent, lambda a: a.post("/api/slew",
                                                      {"ra": 5.5, "dec": 22.0}))
            text = exc.message
            self.assertIn(expected, text)
            self.assertNotIn("answers now", text,
                             "an error page is not the node answering")
            self.assertNotIn("node is running", text)
            self.assertIn("cannot confirm the node software is reachable", text)

    def test_a_node_that_answers_reads_is_reported_as_running(self):
        """The #267 case: the write fails while the node is up and answering."""
        agent = self.make([refused("Remote end closed connection without response")],
                          [_Response(200, "{}")])
        exc = self.failed(agent, lambda a: a.post("/api/slew",
                                                  {"ra": 5.5, "dec": 22.0}))
        text = exc.message
        self.assertIn("Remote end closed connection without response", text)
        self.assertIn("answers now", text)
        self.assertIn("node is running", text)
        self.assertIn("may still have arrived", text,
                      "a lost reply in the middle of a slew must not read as "
                      "'nothing happened'")

    def test_the_probe_is_a_read_the_control_lock_always_allows(self):
        agent = self.make([refused()], [_Response(200, "{}")])
        self.failed(agent, lambda a: a.post("/api/slew",
                                            {"ra": 5.5, "dec": 22.0}))
        self.assertEqual(self.sessions[1].calls, [("GET", self.BASE + "/api/status")])

    def test_the_pool_that_failed_is_thrown_away(self):
        """One dead socket must not fail every later call in this process."""
        # Session 2 is the replacement pool: the probe runs on it first
        # (without the client header), then later calls use it.
        agent = self.make([refused()],
                          [_Response(200, '{}'), _Response(200, '{}')])
        self.failed(agent, lambda a: a.post("/api/slew", {"ra": 5.5, "dec": 22.0}))
        self.assertTrue(self.sessions[0].closed)
        self.assertIs(agent._session, self.sessions[1],
                      "the replacement pool is the one later calls must use")
        self.assertEqual(self.sessions[1].calls, [("GET", self.BASE + "/api/status")])
        from telescope_mcp.client import CLIENT_HEADER
        self.assertIn(CLIENT_HEADER, self.sessions[1].get_kwargs["headers"])
        self.assertIsNone(self.sessions[1].get_kwargs["headers"][CLIENT_HEADER],
                          "probe must not refresh the control lease")
        self.assertEqual(agent.get("/api/status"), {})

    def test_a_malformed_base_stays_an_api_error(self):
        agent = self.make([requests.exceptions.InvalidURL("bad")],
                          [requests.exceptions.InvalidURL("bad")])
        agent.base = "http://[::1"
        exc = self.failed(agent, lambda a: a.get("/api/status"))
        self.assertIn("<invalid node URL>", exc.message)

    def test_reads_and_writes_fail_the_same_way(self):
        for call in (lambda a: a.get("/api/safety"),
                     lambda a: a.post("/api/slew", {"ra": 5.5, "dec": 22.0})):
            agent = self.make([refused()], [refused()])
            exc = self.failed(agent, call)
            self.assertTrue(exc.message.startswith(
                "Could not reach the node software at "), exc.message)
            self.assertRegex(exc.message, r"\(\/api\/[a-z\/-]+\)")


class RefusalTest(_ScriptedClient):
    """A node that says no is not a node that cannot be reached."""

    def test_a_rejection_carries_the_http_status_and_the_node_message(self):
        agent = self.make([_Response(
            400, '{"error": "Slew rejected by horizon mask"}')])
        exc = self.failed(agent, lambda a: a.post("/api/slew",
                                                  {"ra": 5.5, "dec": 22.0}))
        self.assertEqual(exc.status, 400)
        self.assertIn("HTTP 400", exc.message)
        self.assertIn("Slew rejected by horizon mask", exc.message)
        self.assertNotIn("Could not reach", exc.message,
                         "a refusal must never read as unreachable software")
        self.assertEqual(self.sessions[0].calls,
                         [("POST", self.BASE + "/api/slew")],
                         "a refusal is final; it must not be probed or repeated")

    def test_a_body_without_an_error_field_is_kept(self):
        """A proxy error page is the only record of what went wrong."""
        agent = self.make([_Response(502, "<html>\n  <h1>Bad gateway</h1>\n</html>")])
        exc = self.failed(agent, lambda a: a.get("/api/status"))
        self.assertIn("HTTP 502", exc.message)
        self.assertIn("Bad gateway", exc.message)

    def test_a_slow_node_is_not_a_missing_one(self):
        agent = self.make([requests.Timeout("slow")])
        exc = self.failed(agent, lambda a: a.post("/api/slew",
                                                  {"ra": 5.5, "dec": 22.0}))
        self.assertEqual(exc.status, 504)
        self.assertIn("/api/slew", exc.message)
        self.assertIn("15s", exc.message)
        self.assertIn("node_status", exc.message,
                      "a timed-out slew may still be moving the mount")

    def test_a_single_request_reads_the_slew_timeout_it_was_given(self):
        agent = self.make([requests.Timeout("slow")])
        exc = self.failed(agent, lambda a: a.post("/api/slew", {}, timeout=120.0))
        self.assertIn("120s", exc.message)

    def test_an_image_read_uses_the_same_report(self):
        agent = self.make([refused()], [refused()])
        exc = self.failed(agent, lambda a: a.get_bytes("/api/stacked/preview"))
        self.assertIn(self.BASE, exc.message)
        self.assertIn("/api/stacked/preview", exc.message)

    def test_an_image_refusal_names_the_status(self):
        agent = self.make([_Response(500, "", content=b"")])
        exc = self.failed(agent, lambda a: a.get_bytes("/api/stacked/preview"))
        self.assertIn("HTTP 500", exc.message)



class ProbeHardeningTest(_ScriptedClient):
    def test_deeply_nested_probe_body_still_reports(self):
        deep = "[" * 3000 + "]" * 3000
        agent = self.make([refused()], [_Response(502, deep)])
        exc = self.failed(agent, lambda a: a.get("/api/safety"))
        self.assertIn("HTTP 502", exc.message)

    def test_probe_does_not_follow_redirects(self):
        agent = self.make([refused()], [_Response(302, "")])
        self.failed(agent, lambda a: a.get("/api/safety"))
        self.assertIs(self.sessions[1].get_kwargs.get("allow_redirects"), False)


class ProbeDeadlineTest(_ScriptedClient):
    def test_a_deeply_nested_image_refusal_stays_an_api_error(self):
        deep = "[" * 3000 + "]" * 3000
        agent = self.make([_Response(502, deep, content=deep.encode())])
        exc = self.failed(agent, lambda a: a.get_bytes("/api/stacked/preview"))
        self.assertEqual(exc.status, 502)

    def test_a_probe_that_hangs_does_not_hold_the_report(self):
        import time as _time
        agent = self.make([refused()], [], [])
        agent.PROBE_TIMEOUT_S = 0.2
        agent._probe_once = lambda: _time.sleep(3)
        t0 = _time.monotonic()
        exc = self.failed(agent, lambda a: a.get("/api/safety"))
        self.assertLess(_time.monotonic() - t0, 2.0)
        self.assertIn("no complete answer", exc.message)
        self.assertIn("may still have arrived", exc.message)

    def test_an_unexpected_probe_error_still_reports(self):
        agent = self.make([refused()], [])

        def boom():
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad Location")

        agent._probe_once = boom
        exc = self.failed(agent, lambda a: a.get("/api/safety"))
        self.assertIn("UnicodeDecodeError", exc.message)
        self.assertIn("may still have arrived", exc.message)



class ProbeWorkerBoundTest(_ScriptedClient):
    def test_a_stuck_probe_is_not_joined_by_another(self):
        import time as _time
        agent = self.make([refused()], [], [refused()], [], [])
        agent.PROBE_TIMEOUT_S = 0.1
        calls = []
        agent._probe_once = lambda: (calls.append(1), _time.sleep(2))
        self.failed(agent, lambda a: a.get("/api/safety"))
        exc = self.failed(agent, lambda a: a.get("/api/safety"))
        self.assertEqual(len(calls), 1)
        self.assertIn("still unanswered", exc.message)


if __name__ == "__main__":
    unittest.main()
