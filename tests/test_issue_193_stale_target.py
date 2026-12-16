"""Issue #193: a stale config photometry.target (T CrB) must not hijack
frames whose FITS OBJECT names a different target."""
import logging
import unittest
from unittest.mock import patch

import src.photometry as phot


def _run(header_obj, tgt, explicit=False, ra=78.0, dec=53.7):
    from astropy.io import fits
    import numpy as np, tempfile, os
    hdr = fits.Header()
    hdr["OBJECT"] = header_obj
    hdr["RA"] = ra
    hdr["DEC"] = dec
    hdr["IMAGETYP"] = "Light"
    d = tempfile.mkdtemp()
    p = os.path.join(d, "f.fits")
    fits.PrimaryHDU(np.zeros((8, 8), dtype="float32"), header=hdr).writeto(p)
    t = dict(tgt)
    if explicit:
        t["_explicit"] = True
    cfg = {"photometry": {"target": t}}
    _, rej = phot.run_pipeline_ex(p, cfg)
    return rej


class StaleTarget(unittest.TestCase):
    TCRB = {"name": "T CrB", "ra_deg": 239.88, "dec_deg": 25.92}

    def test_stale_config_target_ignored(self):
        rej = _run("R Aur", self.TCRB)
        self.assertNotEqual((rej or {}).get("target_name"), "T CrB")

    def test_explicit_override_still_wins(self):
        rej = _run("R Aur", self.TCRB, explicit=True)
        self.assertEqual((rej or {}).get("target_name"), "T CrB")

    def test_placeholder_object_uses_config(self):
        rej = _run("Manual RA 15.9h", self.TCRB, ra=241.0, dec=27.5)
        self.assertEqual((rej or {}).get("target_name"), "T CrB")

    def test_placeholder_far_from_the_config_target_ignores_it(self):
        """Starfront 2026-12-15: a test frame at RA 356° was photometered as
        T CrB, and an empty-field recenter tried to slew there."""
        rej = _run("Manual RA 23.7322h", self.TCRB, ra=355.98, dec=14.23)
        self.assertNotEqual((rej or {}).get("target_name"), "T CrB")

    def test_frame_named_for_the_config_target_keeps_its_coords_however_far(self):
        seen = {}

        def fake_wcs(path, ra, dec, **kw):
            seen["target"] = (ra, dec)
            return None

        with patch.object(phot, "_ensure_wcs", side_effect=fake_wcs):
            _run("T CrB", self.TCRB, ra=355.98, dec=14.23)
        self.assertEqual(seen.get("target"), (239.88, 25.92))

    def test_explicit_override_holds_however_far(self):
        rej = _run("Manual RA 23.7322h", self.TCRB, explicit=True, ra=355.98, dec=14.23)
        self.assertEqual((rej or {}).get("target_name"), "T CrB")


if __name__ == "__main__":
    unittest.main()
