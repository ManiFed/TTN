"""Public routes must not publish node credentials or home locations."""

from __future__ import annotations

import unittest

from tests.fuzz import pgtmp

SECRETS = ("recovery_token", "recovery_secret", "api_key", "owner_email")


@unittest.skipUnless(pgtmp.available(), "PostgreSQL not installed")
class PublicNodePrivacyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cloud import db, registry
        import cloud.server as server
        cls.pg = pgtmp.TempPostgres()
        cls.pg.__enter__()
        db.init(cls.pg.dsn)
        cls.db, cls.registry = db, registry
        cls.client = server.create_app({"server": {"admin_key": "k"}}).test_client()
        cls.creds = registry.register_node(
            {"latitude": 40.123456, "longitude": -73.654321,
             "owner_name": "Private Person", "telescope_serial": "SERIAL-1"})
        cls.headers = {"X-Node-Id": cls.creds["node_id"],
                       "X-Api-Key": cls.creds["api_key"]}

    @classmethod
    def tearDownClass(cls):
        cls.db._pool.closeall()
        cls.db._pool = None
        cls.pg.__exit__(None, None, None)

    def beat(self, **body):
        return self.client.post("/api/v1/nodes/heartbeat", json=body,
                                headers=self.headers).get_json()

    def test_status_is_counts_only(self):
        body = self.client.get("/api/v1/network/status").get_json()
        self.assertNotIn("nodes", body)
        self.assertEqual(body["nodes_total"], 1)
        self.assertNotIn("Private Person", str(body))

    def test_fleet_location_is_coarse(self):
        self.beat(state={"phase": "idle"})
        row = self.client.get("/api/v1/network/fleet").get_json()["fleet"][0]
        self.assertEqual((row["latitude"], row["longitude"]), (40.1, -73.7))

    def test_own_row_has_no_credentials(self):
        row = self.client.get("/api/v1/nodes/me", headers=self.headers).get_json()
        self.assertFalse(set(SECRETS) & set(row))

    def test_published_token_no_longer_rekeys(self):
        self.db.execute("UPDATE nodes SET recovery_token = 'leaked'")
        self.assertIsNone(self.registry.rekey_node(self.creds["node_id"], "leaked"))
        self.db.init(self.pg.dsn)  # a restart erases what is left
        row = self.db.query_one("SELECT recovery_token FROM nodes")
        self.assertEqual(row["recovery_token"], "")

    def test_heartbeat_replaces_a_stale_token_only_when_asked(self):
        self.db.execute("UPDATE nodes SET recovery_secret = ''")
        self.assertNotIn("recovery_token", self.beat())  # old agent
        token = self.beat(recovery_check="")["recovery_token"]
        check = self.registry.recovery_check(token)
        self.assertNotIn("recovery_token", self.beat(recovery_check=check))
        self.assertIsNotNone(
            self.registry.rekey_node(self.creds["node_id"], token))
