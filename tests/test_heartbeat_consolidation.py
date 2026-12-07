#!/usr/bin/env python3
"""
Heartbeat write consolidation, against a throwaway local PostgreSQL:

  * one transaction per beat; the wide `nodes` row is written at most every
    HEARTBEAT_WRITE_MIN_S (first contact, gaps and clock changes always write),
  * node_live_state is still written on every beat,
  * dark-time accrual works through the transaction path and is not
    double-counted by overlapping beats,
  * a failing live-state/accounting statement never undoes the beat.

Skipped when no local postgres is reachable.
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from cloud import registry

TEST_DB_NAME = "ttn_heartbeat_test"
ADMIN_URL = "postgresql://boundless@/boundless?host=/tmp"
TEST_URL = f"postgresql://boundless@/{TEST_DB_NAME}?host=/tmp"


def _postgres_available() -> bool:
    try:
        import psycopg2
        psycopg2.connect(ADMIN_URL).close()
        return True
    except Exception:
        return False


def _iso(offset_s: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).isoformat()


class WriteDueTest(unittest.TestCase):
    """Pure decision logic -- no database."""

    def row(self, age_s=5.0, **kw):
        base = {"first_heartbeat_at": _iso(-1000), "last_heartbeat": _iso(-age_s),
                "clock_skew_s": 0.1, "clock_qualified_at": ""}
        base.update(kw)
        return base

    def test_recent_beat_is_throttled(self):
        self.assertFalse(registry.heartbeat_write_due(self.row(age_s=5)))

    def test_due_after_interval(self):
        self.assertTrue(registry.heartbeat_write_due(
            self.row(age_s=registry.HEARTBEAT_WRITE_MIN_S + 1)))

    def test_first_contact_and_unparseable_always_write(self):
        self.assertTrue(registry.heartbeat_write_due(self.row(first_heartbeat_at="")))
        self.assertTrue(registry.heartbeat_write_due(self.row(last_heartbeat=None)))
        self.assertTrue(registry.heartbeat_write_due(self.row(last_heartbeat="junk")))

    def test_gap_after_outage_writes_immediately(self):
        self.assertTrue(registry.heartbeat_write_due(self.row(age_s=3600)))

    def test_clock_changes_force_a_write(self):
        r = self.row(age_s=5)
        self.assertFalse(registry.heartbeat_write_due(r, clock=(0.15, False)))
        self.assertTrue(registry.heartbeat_write_due(r, clock=(0.1, True)))   # qualified flipped
        self.assertTrue(registry.heartbeat_write_due(r, clock=(2.0, False)))  # skew jump
        self.assertTrue(registry.heartbeat_write_due(
            self.row(age_s=5, clock_skew_s=None), clock=(0.1, False)))


@unittest.skipUnless(_postgres_available(), "local postgres not reachable")
class HeartbeatEndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from cloud import db, server
        admin = psycopg2.connect(ADMIN_URL)
        admin.autocommit = True
        cur = admin.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        cur.execute(f"CREATE DATABASE {TEST_DB_NAME}")
        admin.close()
        db.init(TEST_URL)
        cls.db = db
        cls.client = server.app.test_client()

    @classmethod
    def tearDownClass(cls):
        import psycopg2
        if cls.db._pool is not None:
            cls.db._pool.closeall()
            cls.db._pool = None
        admin = psycopg2.connect(ADMIN_URL)
        admin.autocommit = True
        admin.cursor().execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        admin.close()

    def setUp(self):
        for t in ("node_live_state", "node_night_utilization", "nodes"):
            self.db.execute(f"DELETE FROM {t}")
        self.key = "k" * 43
        self.db.execute(
            "INSERT INTO nodes (node_id, api_key, latitude, longitude, registered_at, status)"
            " VALUES ('hb1', %s, 10, 10, %s, 'active')",
            (registry._hash_api_key(self.key), _iso()))
        self.hdr = {"X-Node-Id": "hb1", "X-Api-Key": self.key}

    def beat(self, **body):
        r = self.client.post("/api/v1/nodes/heartbeat", json=body, headers=self.hdr)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r

    def node(self):
        return self.db.query_one("SELECT * FROM nodes WHERE node_id='hb1'")

    def live(self):
        return self.db.query_one("SELECT * FROM node_live_state WHERE node_id='hb1'")

    def test_first_beat_writes_row_and_live_state(self):
        self.beat(conditions={"sky_temp_c": -20}, state={"phase": "idle"})
        n = self.node()
        self.assertTrue(n["first_heartbeat_at"])
        self.assertIn("sky_temp_c", n["last_conditions"])
        self.assertEqual(self.live()["phase"], "idle")

    def test_rapid_beats_only_touch_live_state(self):
        self.beat(conditions={"v": 1}, state={"phase": "idle"})
        first = self.node()
        self.beat(conditions={"v": 2}, state={"phase": "exposing", "is_dark": True})
        second = self.node()
        self.assertEqual(first["last_heartbeat"], second["last_heartbeat"])
        self.assertEqual(first["last_conditions"], second["last_conditions"])
        self.assertEqual(self.live()["phase"], "exposing")      # live state is current

    def test_beat_after_interval_refreshes_row(self):
        self.beat(conditions={"v": 1}, state={"phase": "idle"})
        self.db.execute("UPDATE nodes SET last_heartbeat=%s WHERE node_id='hb1'",
                        (_iso(-(registry.HEARTBEAT_WRITE_MIN_S + 5)),))
        old = self.node()["last_heartbeat"]
        self.beat(conditions={"v": 2}, state={"phase": "idle"})
        n = self.node()
        self.assertGreater(n["last_heartbeat"], old)
        self.assertIn('"v": 2', n["last_conditions"])

    def test_clock_folded_into_same_write_and_change_forces_it(self):
        self.beat(clock_skew_s=0.05, clock_qualified=False)
        self.assertAlmostEqual(self.node()["clock_skew_s"], 0.05)
        self.assertFalse(self.node()["clock_qualified_at"])
        self.beat(clock_skew_s=0.05, clock_qualified=True)       # inside throttle window
        self.assertTrue(self.node()["clock_qualified_at"])

    def test_statement_count_on_a_throttled_beat(self):
        self.beat(state={"phase": "idle"})                       # first contact, writes row
        calls = []
        real_exec, real_query = self.db.Tx.execute, self.db.Tx.query
        with mock.patch.object(self.db.Tx, "execute",
                               lambda s, sql, p=(): (calls.append(sql), real_exec(s, sql, p))[1]), \
             mock.patch.object(self.db.Tx, "query",
                               lambda s, sql, p=(): (calls.append(sql), real_query(s, sql, p))[1]):
            self.beat(state={"phase": "idle", "is_dark": False})
        writes = [c for c in calls if "UPDATE nodes" in c]
        self.assertEqual(writes, [])                             # wide row untouched
        self.assertEqual(sum("node_live_state" in c and "INSERT" in c for c in calls), 1)

    def test_accrual_through_transaction_path(self):
        self.beat(state={"phase": "exposing", "is_dark": True}, heartbeat_s=5)
        self.db.execute("UPDATE node_live_state SET updated_at=%s WHERE node_id='hb1'",
                        (_iso(-5),))
        self.beat(state={"phase": "exposing", "is_dark": True}, heartbeat_s=5)
        u = self.db.query_one("SELECT * FROM node_night_utilization WHERE node_id='hb1'")
        self.assertIsNotNone(u)
        self.assertAlmostEqual(u["observing_s"], 5.0, delta=1.0)
        self.assertAlmostEqual(u["dark_s"], u["observing_s"], delta=0.01)

    def test_failing_live_state_does_not_undo_the_beat(self):
        def boom(node_id, state, tx=None, **kw):
            tx.execute("SELECT * FROM table_that_does_not_exist")
        with mock.patch("cloud.live.record_state", side_effect=boom):
            self.beat(conditions={"v": 9}, state={"phase": "idle"})
        self.assertIn('"v": 9', self.node()["last_conditions"])  # nodes write survived
        # and the connection went back to the pool in a usable state
        self.beat(state={"phase": "idle"})
        self.assertEqual(self.live()["phase"], "idle")

    def test_accounting_failure_is_isolated_by_savepoint(self):
        from cloud import live
        self.beat(state={"phase": "exposing", "is_dark": True}, heartbeat_s=5)
        with mock.patch.object(live, "_accrue_utilization",
                               side_effect=lambda *a, tx=None, **k:
                               tx.execute("SELECT * FROM nope")):
            self.beat(state={"phase": "slewing", "is_dark": True}, heartbeat_s=5)
        self.assertEqual(self.live()["phase"], "slewing")        # upsert still landed


if __name__ == "__main__":
    unittest.main()
