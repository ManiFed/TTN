"""A batch emailed by hand must not be batched again."""

import unittest

from cloud import data_pipeline

TEST_DB_NAME = "boundless_batch_marking_test"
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
class BatchMarkingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from cloud import db
        admin = psycopg2.connect(ADMIN_URL)
        admin.autocommit = True
        cur = admin.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME}")
        cur.execute(f"CREATE DATABASE {TEST_DB_NAME}")
        admin.close()
        db.init(TEST_URL)
        cls.db = db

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

    def test_hand_marked_batch_is_not_batched_again(self):
        import tempfile
        self.db.execute(
            "INSERT INTO measurements (node_id, target_name, bjd, hjd, magnitude,"
            " uncertainty, filter, comparison_stars, quality_flag,"
            " validation_status, received_at) VALUES ('nd_1','Z Cam',"
            " 2461251.7151274,2461251.71434,11.6,0.09,'CV',14,'good',"
            " 'consistent','2020-01-01T00:00:00+00:00')")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"aavso": {"observer_code": "TEST", "audit_dir": tmp}}
            self.assertEqual(data_pipeline.submit_pending_batch(cfg)["n_obs"], 1)
            # Marked by hand before the fix: the flag is set, rows are not.
            self.db.execute("UPDATE aavso_batches SET manually_submitted = 1")
            self.assertEqual(
                data_pipeline.submit_pending_batch(cfg)["status"], "empty")


if __name__ == "__main__":
    unittest.main()
