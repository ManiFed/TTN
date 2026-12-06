"""Open node registration is capped per source address."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import cloud.server as server

CREDS = {"node_id": "node_x", "api_key": "k"}


class RegisterRateLimitTest(unittest.TestCase):
    def setUp(self):
        server._register_times.clear()
        self.client = server.create_app({"server": {"admin_key": "k"}}).test_client()

    def register(self, forwarded="203.0.113.1"):
        return self.client.post("/api/v1/nodes/register", json={},
                                headers={"X-Forwarded-For": forwarded}).status_code

    @patch("cloud.server.registry.register_node", return_value=CREDS)
    def test_cap_applies_per_source(self, register_node):
        for _ in range(server._REGISTER_MAX_PER_SOURCE):
            self.assertEqual(self.register(), 200)
        self.assertEqual(self.register(), 429)
        self.assertEqual(register_node.call_count, server._REGISTER_MAX_PER_SOURCE)
        self.assertEqual(self.register("198.51.100.7"), 200)
        # A caller-supplied header entry does not buy a fresh budget.
        self.assertEqual(self.register("1.2.3.4, 203.0.113.1"), 429)

    @patch("cloud.server.registry.register_node", side_effect=ValueError("bad"))
    def test_rejected_registrations_do_not_count(self, _register_node):
        for _ in range(server._REGISTER_MAX_PER_SOURCE + 1):
            self.assertEqual(self.register(), 400)


if __name__ == "__main__":
    unittest.main()
