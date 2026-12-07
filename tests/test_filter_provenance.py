import unittest

from src.calibration_identity import response_fingerprint, with_filter


class FilterProvenanceTests(unittest.TestCase):
    CFG = {"photometry": {"filter_name": "CV"}}

    def test_with_filter_overrides_band_and_identity(self):
        out = with_filter(self.CFG, "LP")
        self.assertEqual(out["photometry"]["filter_name"], "LP")
        self.assertEqual(out["photometry"]["filter_id"], "LP")
        self.assertEqual(self.CFG["photometry"]["filter_name"], "CV")  # not mutated

    def test_fingerprint_differs_by_filter(self):
        self.assertNotEqual(response_fingerprint(self.CFG),
                            response_fingerprint(with_filter(self.CFG, "IR")))

    def test_blank_filter_keeps_config(self):
        self.assertIs(with_filter(self.CFG, ""), self.CFG)


if __name__ == "__main__":
    unittest.main()
