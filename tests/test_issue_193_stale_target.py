"""Issue #193: a stale config photometry.target (T CrB) must not hijack
frames whose FITS OBJECT names a different target."""
import logging
import unittest
from unittest.mock import patch

import src.photometry as phot


def _run(header_obj, tgt, explicit=False):
    from astropy.io import fits
    import numpy as np, tempfile, os
    hdr = fits.Header()
    hdr["OBJECT"] = header_obj
    hdr["RA"] = 78.0
    hdr["DEC"] = 53.7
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
        rej = _run("Manual RA 5.2h", self.TCRB)
        self.assertEqual((rej or {}).get("target_name"), "T CrB")


if __name__ == "__main__":
    unittest.main()
