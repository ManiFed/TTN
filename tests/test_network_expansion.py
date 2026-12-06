"""Focused acceptance tests for calibration and the durable outbox."""

import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

from cloud.calibration import fit_samples
from src.durable_outbox import DurableOutbox


class CalibrationModelTests(unittest.TestCase):
    def test_recovers_injected_terms_on_held_out_stars(self):
        rng = np.random.default_rng(12)
        rows = []
        for night in range(8):
            for star in range(80):
                color = -0.3 + 2.0 * star / 79
                airmass = 1.0 + 1.2 * ((star + night) % 11) / 10
                bjd = 2460000.0 + night
                offset, cterm, extinction, drift = 0.08, 0.035, 0.12, 0.001
                residual = offset + cterm * (color - 0.7) + extinction * (airmass - 1) \
                    + drift * (bjd - 2460003.5)
                catalog = 11 + star / 40
                frame_zp = 20.0
                instr = catalog + residual - frame_zp + rng.normal(0, 0.006)
                rows.append({"source_key": f"star-{star}", "bjd": bjd,
                             "instrumental_mag": instr, "frame_zero_point": frame_zp,
                             "instrumental_err": 0.006, "catalog_mag": catalog,
                             "catalog_err": 0.004, "catalog_color": color,
                             "airmass": airmass})
        fit = fit_samples(rows, "V")
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit["offset"], 0.08, delta=0.01)
        self.assertAlmostEqual(fit["color_term"], 0.035, delta=0.01)
        self.assertAlmostEqual(fit["extinction"], 0.12, delta=0.01)
        self.assertLess(fit["weighted_rms"], 0.02)


class DurableOutboxTests(unittest.TestCase):
    def test_more_than_legacy_record_limit_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            box = DurableOutbox(Path(td) / "outbox.db", max_bytes=10_000_000)
            for i in range(650):
                self.assertTrue(box.enqueue("measurement", {"i": i},
                                            idempotency_key=f"m-{i}", priority=100))
            self.assertEqual(box.count("measurement"), 650)
            self.assertFalse(box.enqueue("measurement", {"i": 0},
                                         idempotency_key="m-0", priority=100))


if __name__ == "__main__":
    unittest.main()
