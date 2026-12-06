"""Ghost registrations: don't mint them, don't count them.

Production showed 7,251 registered nodes with one online. Two causes: an agent
without credentials registers a fresh row on every attempt, and the public
counter counted every row ever inserted. These tests pin both fixes.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import cloud.registry as registry
import cloud.server as server

CREDS = {"node_id": "node_old", "api_key": "k", "recovery_token": "r"}
BODY = {"telescope_serial": "SN123", "latitude": 40.9, "longitude": -73.7,
        "telescope_model": "ZWO Seestar S50"}


class AnonymousRegisterReusesGhostTest(unittest.TestCase):
    def setUp(self):
        server._register_times.clear()
        self.client = server.create_app({"server": {"admin_key": "k"}}).test_client()

    def post(self, body):
        return self.client.post("/api/v1/nodes/register", json=dict(body))

    @patch("cloud.server.registry.register_node", return_value=CREDS)
    @patch("cloud.server.registry.find_reusable_ghost", return_value="node_old")
    def test_same_telescope_gets_its_ghost_back(self, find, register):
        self.assertEqual(self.post(BODY).status_code, 200)
        find.assert_called_once_with("SN123", 40.9, -73.7)
        info = register.call_args.args[0]
        self.assertEqual(info["node_id"], "node_old")
        self.assertTrue(register.call_args.kwargs["trusted_relink"])

    @patch("cloud.server.registry.register_node", return_value=CREDS)
    @patch("cloud.server.registry.find_reusable_ghost", return_value=None)
    def test_new_telescope_registers_normally(self, _find, register):
        self.assertEqual(self.post(BODY).status_code, 200)
        self.assertNotIn("node_id", register.call_args.args[0])
        self.assertFalse(register.call_args.kwargs["trusted_relink"])

    @patch("cloud.server.registry.register_node", return_value=CREDS)
    @patch("cloud.server.registry.find_reusable_ghost")
    def test_explicit_node_id_is_never_redirected(self, find, register):
        """A node re-registering itself proves ownership with its own key;
        it must not be swapped onto some other row."""
        self.post({**BODY, "node_id": "node_mine", "api_key": "secret"})
        find.assert_not_called()
        self.assertFalse(register.call_args.kwargs["trusted_relink"])


class FindReusableGhostTest(unittest.TestCase):
    def test_no_serial_never_matches(self):
        """Without a serial there is nothing that identifies the instrument,
        so two strangers' first registrations must stay separate rows."""
        with patch.object(registry, "db") as db:
            self.assertIsNone(registry.find_reusable_ghost("", 40.9, -73.7))
            db.query_one.assert_not_called()

    def test_only_unclaimed_never_checked_in_rows_qualify(self):
        with patch.object(registry, "db") as db:
            db.query_one.return_value = {"node_id": "node_old"}
            self.assertEqual(
                registry.find_reusable_ghost("SN123", 40.9, -73.7), "node_old")
            sql = db.query_one.call_args.args[0]
        self.assertIn("nm.node_id IS NULL", sql)        # no owner
        self.assertIn("first_heartbeat_at, '') = ''", sql)  # never checked in


class PublicCountTest(unittest.TestCase):
    def test_count_excludes_ghosts_and_folds_reinstalls(self):
        with patch.object(registry, "db") as db:
            db.query_one.return_value = {"n": 4}
            self.assertEqual(registry.count_nodes(), 4)
            sql = db.query_one.call_args.args[0]
        self.assertIn(registry.CHECKED_IN_SQL, sql)
        self.assertIn("COUNT(DISTINCT", sql)
        self.assertIn("telescope_serial", sql)


class TrustedRelinkRotatesSecretsTest(unittest.TestCase):
    def test_reused_ghost_gets_fresh_recovery_token(self):
        existing = {"node_id": "node_old", "api_key": "scrypt$old",
                    "recovery_secret": "old-recovery"}
        with patch.object(registry, "db") as db, \
             patch.object(registry, "fetch_light_pollution", return_value=(20.0, 5)):
            db.query_one.return_value = existing
            creds = registry.register_node(
                {**BODY, "node_id": "node_old"}, trusted_relink=True)
        self.assertEqual(creds["node_id"], "node_old")
        self.assertNotEqual(creds["recovery_token"], "old-recovery")


if __name__ == "__main__":
    unittest.main()
