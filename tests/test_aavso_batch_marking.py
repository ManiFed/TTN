"""A batch emailed by hand must not be batched again."""

import unittest
from unittest import mock

from cloud import data_pipeline

_OLD_BATCH = "\n".join([
    "#TYPE=Extended",
    "#OBSCODE=EGBA",
    "#SOFTWARE=The Telescope Net Node v1",
    "#DELIM=,",
    "#DATE=BJD",
    "#OBSTYPE=CCD",
    "#NAME,DATE,MAG,MERR,FILT,TRANS,MTYPE,CNAME,CMAG,KNAME,KMAG,AMASS,"
    "GROUP,CHART,NOTES",
    "Z Cam,2461216.640118,11.762,0.393,CV,NO,DIFF,ENSEMBLE,na,na,na,1.50,na,na,"
    "fwhm=8.23|snr=42.8|comp=12|zp_scatter=0.392|node=seestar-live-001|"
    "quality=acceptable|fits=bs_science_55_bmccg.fits",
    "",
])

_NEW_BATCH = "\n".join([
    "#TYPE=Extended",
    "#OBSCODE=EGBA",
    "#DELIM=,",
    "#DATE=HJD",
    "#NAME,DATE,MAG,MERR,FILT,TRANS,MTYPE,CNAME,CMAG,KNAME,KMAG,AMASS,"
    "GROUP,CHART,NOTES",
    "Z Cam,2461216.638514,11.762,0.393,CV,NO,DIFF,ENSEMBLE,na,na,na,1.50,na,na,"
    "fwhm=8.23|snr=42.8|comp=12|zp_scatter=0.392|node=seestar-live-001|"
    "quality=acceptable|fits=bs_science_55_bmccg.fits|bjd_tdb=2461216.639221",
    "",
])


class _FakeDB:
    def __init__(self, file_text):
        self.file_text = file_text
        self.updates = []
        self.statements = []

    def query_one(self, sql, params=None):
        return {"file_text": self.file_text}

    def executemany(self, sql, rows):
        self.updates.extend(rows)

    def execute(self, sql, params=None):
        self.statements.append(sql)


def _mark(file_text):
    fake = _FakeDB(file_text)
    with mock.patch.object(data_pipeline, "db", fake):
        data_pipeline.mark_batch_measurements(7)
    return fake


class BatchDateFormatTest(unittest.TestCase):
    """Older batches have no bjd_tdb note; the DATE column carried the BJD."""

    def test_older_bjd_date_column_marks_the_observation(self):
        fake = _mark(_OLD_BATCH)
        self.assertEqual(
            fake.updates,
            [("seestar-live-001", "Z Cam", "CV", 2461216.640118)])
        self.assertTrue(any("reconciled = 1" in s for s in fake.statements))

    def test_new_bjd_note_still_marks_the_observation(self):
        fake = _mark(_NEW_BATCH)
        self.assertEqual(
            fake.updates,
            [("seestar-live-001", "Z Cam", "CV", 2461216.639221)])
        self.assertTrue(any("reconciled = 1" in s for s in fake.statements))

    def test_unmatched_observation_keeps_the_batch_pending(self):
        # An HJD column is not a BJD, so these rows cannot be matched safely.
        fake = _mark(_NEW_BATCH.replace("|bjd_tdb=2461216.639221", ""))
        self.assertEqual(fake.updates, [])
        self.assertFalse(any("reconciled = 1" in s for s in fake.statements),
                         "an unmatched batch must stay pending, not reconciled")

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
