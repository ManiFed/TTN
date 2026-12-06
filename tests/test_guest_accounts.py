"""Guest accounts: setup without sign-in, and what a node key must never open."""

import sqlite3
import unittest
from unittest.mock import patch

from cloud import auth, browser_auth, guest, server


class _SqliteDb:
    """The handful of tables involved, in memory, with the real SQL."""

    def __init__(self):
        self.c = sqlite3.connect(":memory:", check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
            CREATE TABLE users (user_id TEXT PRIMARY KEY, email TEXT UNIQUE,
                password_hash TEXT, salt TEXT, role TEXT DEFAULT 'member',
                created_at TEXT, last_login TEXT);
            CREATE TABLE members (user_id TEXT PRIMARY KEY, display_name TEXT, created_at TEXT);
            CREATE TABLE node_members (node_id TEXT, user_id TEXT, claimed_at TEXT,
                PRIMARY KEY (node_id, user_id));
            CREATE TABLE sessions (token_hash TEXT, user_id TEXT, created_at TEXT,
                last_used_at TEXT, expires_at TEXT);
            CREATE TABLE auth_browser_sessions (code TEXT, status TEXT,
                user_id TEXT DEFAULT '', token TEXT DEFAULT '', created_at TEXT,
                approved_at TEXT, expires_at TEXT);
        """)

    def execute(self, sql, params=(), returning_id=False):
        self.c.execute(sql.replace("%s", "?"), params)
        return 0  # as cloud.db.execute does without returning_id

    def query(self, sql, params=()):
        return [dict(r) for r in self.c.execute(sql.replace("%s", "?"), params)]

    def query_one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None


class _Base(unittest.TestCase):
    def setUp(self):
        self.db = _SqliteDb()
        for module in (guest, auth, browser_auth):
            patcher = patch.object(module, "db", self.db)
            patcher.start()
            self.addCleanup(patcher.stop)
        server._guest_creations.clear()

    def user(self, user_id):
        return self.db.query_one("SELECT * FROM users WHERE user_id = %s", (user_id,))


class GuestClaim(_Base):
    def test_unowned_node_gets_a_guest(self):
        result = guest.claim("node_a", "Back garden")
        self.assertTrue(result["created"])
        self.assertTrue(result["token"])
        self.assertEqual(self.user(result["user_id"])["role"], "guest")

    def test_same_node_returns_to_the_same_guest(self):
        first = guest.claim("node_a")
        again = guest.claim("node_a")
        self.assertEqual(again["user_id"], first["user_id"])
        self.assertFalse(again["created"])
        self.assertNotEqual(again["token"], first["token"])

    def test_node_with_a_real_owner_is_refused(self):
        self.db.execute("INSERT INTO users (user_id, email) VALUES ('u_real','a@b.co')")
        self.db.execute("INSERT INTO node_members VALUES ('node_a','u_real','now')")
        with self.assertRaises(guest.AlreadyOwned):
            guest.claim("node_a")

    def test_upgrade_keeps_the_account_and_closes_the_node_key_route(self):
        user_id = guest.claim("node_a")["user_id"]
        guest.upgrade(user_id, "me@example.com", "long enough")
        self.assertEqual(self.user(user_id)["role"], "member")
        self.assertEqual(auth.login("me@example.com", "long enough")["user_id"], user_id)
        with self.assertRaises(guest.AlreadyOwned):
            guest.claim("node_a")

    def test_overlapping_claims_share_one_account(self):
        first = guest.claim("node_a")
        with patch.object(guest, "_owners", return_value=[]):
            second = guest.claim("node_a")
        self.assertEqual(second["user_id"], first["user_id"])
        self.assertFalse(second["created"])

    def test_released_node_cannot_reopen_an_upgraded_account(self):
        user_id = guest.claim("node_a")["user_id"]
        guest.upgrade(user_id, "me@example.com", "long enough")
        self.db.execute("DELETE FROM node_members")
        with self.assertRaises(guest.AlreadyOwned):
            guest.claim("node_a")

    def test_upgrade_rejects_bad_input_and_taken_email(self):
        user_id = guest.claim("node_a")["user_id"]
        self.db.execute("INSERT INTO users (user_id, email) VALUES ('u_x','a@b.co')")
        for email, password in (("nope", "long enough"), ("c@d.co", "short"),
                                ("a@b.co", "long enough"), ("x@guest.invalid", "long enough")):
            with self.assertRaises(ValueError):
                guest.upgrade(user_id, email, password)
        self.assertEqual(self.user(user_id)["role"], "guest")


class GuestEndpoints(_Base):
    def setUp(self):
        super().setUp()
        self.http = server.app.test_client()

    def claim(self, node_id):
        with patch("cloud.server.registry.authenticate",
                   return_value={"node_id": node_id}):
            return self.http.post("/api/v1/nodes/guest", json={},
                                  headers={"X-Node-Id": node_id, "X-Api-Key": "k"})

    def test_a_node_key_is_required(self):
        with patch("cloud.server.registry.authenticate", return_value=None):
            self.assertEqual(self.http.post("/api/v1/nodes/guest", json={}).status_code, 401)

    def test_creation_is_rate_limited_but_returning_is_not(self):
        for i in range(server._GUEST_MAX_PER_SOURCE):
            self.assertEqual(self.claim(f"node_{i}").status_code, 200)
        self.assertEqual(self.claim("node_new").status_code, 429)
        server._guest_creations.clear()
        for _ in range(server._GUEST_MAX_PER_SOURCE + 2):
            self.assertEqual(self.claim("node_0").status_code, 200)

    def test_email_link_is_single_use_and_signs_nobody_in(self):
        user_id = guest.claim("node_a")["user_id"]
        link = browser_auth.start_upgrade("https://api.example.invalid/", user_id)
        code = link["url"].split("code=")[1].split("&")[0]
        self.assertNotEqual(browser_auth.poll(code)["status"], "approved")
        self.assertFalse(browser_auth.approve(code, "u_other", "token"))
        body = {"code": code, "email": "me@example.com", "password": "long enough"}
        self.assertEqual(self.http.post("/api/v1/auth/browser/upgrade",
                                        json=body).status_code, 200)
        self.assertEqual(self.http.post("/api/v1/auth/browser/upgrade",
                                        json=body).status_code, 400)


if __name__ == "__main__":
    unittest.main()
