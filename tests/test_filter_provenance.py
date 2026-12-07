import unittest

from src.calibration_identity import (
    resolve_band, response_fingerprint, with_filter)


class FilterProvenanceTests(unittest.TestCase):
    CFG = {"photometry": {"filter_name": "CV"}}

    def test_with_filter_overrides_band_and_identity(self):
        out = with_filter(self.CFG, "LP")
        self.assertEqual(out["photometry"]["filter_name"], "LP")
        self.assertEqual(out["photometry"]["filter_id"], "LP")
        self.assertEqual(self.CFG["photometry"]["filter_name"], "CV")  # not mutated

    def test_mapped_slot_keeps_identity_from_physical_name(self):
        cfg = {"photometry": {"filter_name": "CV",
                              "filter_bands": {"UV/IR Cut": "CV"}}}
        phot = with_filter(cfg, "UV/IR Cut")["photometry"]
        self.assertEqual((phot["filter_name"], phot["filter_id"]),
                         ("CV", "UV/IR Cut"))

    def test_configured_band_keeps_physical_filter_id(self):
        cfg = {"photometry": {"filter_name": "CV", "filter_id": "Baader-UV/IR"}}
        out = with_filter(cfg, "CV")
        self.assertEqual(out["photometry"]["filter_id"], "Baader-UV/IR")
        self.assertEqual(response_fingerprint(cfg), response_fingerprint(out))

    def test_resolve_band(self):
        phot = {"filter_name": "CV", "filter_bands": {"LP": "CV"}}
        self.assertEqual(resolve_band(phot, "LP"), ("CV", "LP"))
        self.assertEqual(resolve_band(phot, "cv"), ("CV", "CV"))
        self.assertIsNone(resolve_band(phot, "R"))

    def test_fingerprint_differs_by_filter(self):
        self.assertNotEqual(response_fingerprint(self.CFG),
                            response_fingerprint(with_filter(self.CFG, "IR")))

    def test_blank_filter_keeps_config(self):
        self.assertIs(with_filter(self.CFG, ""), self.CFG)


if __name__ == "__main__":
    unittest.main()
