#!/usr/bin/env python3
"""
DB pool behaviour against a throwaway local PostgreSQL: bounded waiting instead
of instant PoolError, timeout reporting, idempotent release, dead-connection
replacement, and no leaked slots under contention.

Skipped when no local postgres is reachable.
"""

import threading
import time
import unittest
from unittest import mock

TEST_DB_NAME = "ttn_pool_test"
ADMIN_URL = "postgresql://boundless@/boundless?host=/tmp"
TEST_URL = f"postgresql://boundless@/{TEST_DB_NAME}?host=/tmp"


def _postgres_available() -> bool:
    try:
        import psycopg2
        psycopg2.connect(ADMIN_URL).close()
        return True
    except Exception:
        return False


@unittest.skipUnless(_postgres_available(), "local postgres not reachable")
class DbPoolTest(unittest.TestCase):
    POOL = 3

    @classmethod
    def setUpClass(cls):
        import psycopg2
        admin = psycopg2.connect(ADMIN_URL)
        admin.autocommit = True
        cur = admin.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        cur.execute(f"CREATE DATABASE {TEST_DB_NAME}")
        admin.close()

    @classmethod
    def tearDownClass(cls):
        import psycopg2
        from cloud import db
        if db._pool is not None:
            db._pool.closeall()
            db._pool = None
        admin = psycopg2.connect(ADMIN_URL)
        admin.autocommit = True
        admin.cursor().execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        admin.close()

    def setUp(self):
        from cloud import db
        self.db = db
        if db._pool is not None:
            db._pool.closeall()
        patches = [mock.patch.object(db, "POOL_MAX", self.POOL),
                   mock.patch.object(db, "POOL_MIN", 1),
                   mock.patch.object(db, "POOL_WAIT_S", 5.0)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        db.init(TEST_URL)

    def hold_all(self):
        return [self.db.connect() for _ in range(self.POOL)]

    def test_waits_for_a_free_connection_instead_of_raising(self):
        held = self.hold_all()
        threading.Timer(0.3, lambda: self.db.release(held[0])).start()
        t0 = time.monotonic()
        self.assertEqual(self.db.query_one("SELECT 1 AS ok")["ok"], 1)
        self.assertGreaterEqual(time.monotonic() - t0, 0.25)
        stats = self.db.pool_stats()
        self.assertEqual(stats["waited"], 1)
        self.assertEqual(stats["timeouts"], 0)
        for c in held[1:]:
            self.db.release(c)

    def test_times_out_with_a_clear_error_and_recovers(self):
        held = self.hold_all()
        with mock.patch.object(self.db, "POOL_WAIT_S", 0.2):
            with self.assertRaises(self.db.PoolTimeout) as cm:
                self.db.connect()
        self.assertIn("3/3 in use", str(cm.exception))
        self.assertEqual(self.db.pool_stats()["timeouts"], 1)
        for c in held:
            self.db.release(c)
        self.assertEqual(self.db.query_one("SELECT 2 AS v")["v"], 2)   # usable again

    def test_pooltimeout_is_a_poolerror(self):
        import psycopg2.pool
        self.assertTrue(issubclass(self.db.PoolTimeout, psycopg2.pool.PoolError))

    def test_double_release_cannot_over_credit_the_pool(self):
        c = self.db.connect()
        self.db.release(c)
        self.db.release(c)
        self.db.release(c)
        held = self.hold_all()                  # exactly POOL are available ...
        with mock.patch.object(self.db, "POOL_WAIT_S", 0.2):
            with self.assertRaises(self.db.PoolTimeout):
                self.db.connect()               # ... not POOL + 2
        for h in held:
            self.db.release(h)

    def test_dead_connection_is_replaced_not_handed_out(self):
        c = self.db.connect()
        self.db.release(c)                      # idle in the pool ...
        c.close()                               # ... then the server side dies
        fresh = self.db.connect()
        try:
            self.assertFalse(fresh.closed)
            self.assertGreaterEqual(self.db.pool_stats()["replaced"], 1)
        finally:
            self.db.release(fresh)
        self.assertEqual(self.db.query_one("SELECT 3 AS v")["v"], 3)

    def test_transaction_releases_on_error(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as tx:
                tx.execute("SELECT 1")
                raise RuntimeError("boom")
        self.assertEqual(self.db.pool_stats()["in_use"], 0)

    def test_burst_above_pool_size_completes_without_errors_or_leaks(self):
        errors, done = [], []

        def worker():
            try:
                for _ in range(40):
                    self.db.query_one("SELECT pg_sleep(0.002), 1 AS v")
                done.append(1)
            except Exception as exc:            # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(12)]   # 12 >> 3
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(done), 12)
        stats = self.db.pool_stats()
        self.assertEqual(stats["in_use"], 0)
        self.assertLessEqual(stats["peak"], self.POOL)
        self.assertGreater(stats["waited"], 0)  # it really did contend


if __name__ == "__main__":
    unittest.main()
