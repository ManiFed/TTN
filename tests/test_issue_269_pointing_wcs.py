"""Issue #269: a pointing-only WCS must not put apertures on empty sky.

Starfront 2026-12-10: ASTAP failed on every SS Cyg frame, the node built a
WCS from the mount pointing with an assumed orientation, and the apertures
landed on empty sky (target_not_at_wcs / nonpositive_target_flux); a comp
star was expected ~110 px from where the AAVSO chart puts it. A pointing WCS
is now used only when the stars confirm it, and otherwise the frame is
rejected as pointing_wcs_untrusted.
"""

import math
import warnings

import numpy as np
import pytest
from astropy.io import fits

import src.photometry as photometry
from src.photometry import _pointing_wcs_untrusted, run_pipeline_ex
from tests.validation.synthimg import make_scene

warnings.filterwarnings("ignore")


class TestPointingWcsUntrusted:
    def test_consistent_shift_is_trusted(self):
        snaps = [(6.0, -8.0), (6.5, -7.6), (5.8, -8.3), (6.2, -7.9)]
        assert _pointing_wcs_untrusted(snaps, fwhm_px=4.0) is None

    def test_faint_target_with_three_consistent_comps_is_trusted(self):
        snaps = [None, (3.0, 1.0), (3.2, 0.8), (2.9, 1.1)]
        assert _pointing_wcs_untrusted(snaps, fwhm_px=4.0) is None

    def test_too_few_comps_found(self):
        r = _pointing_wcs_untrusted([(0.0, 0.0), (1.0, 1.0), None, None],
                                    fwhm_px=4.0)
        assert r is not None
        assert r["comps_found"] == 1
        assert "comparison stars" in r["why"]

    def test_no_target_and_only_two_comps(self):
        r = _pointing_wcs_untrusted([None, (1.0, 1.0), (1.2, 0.9), None],
                                    fwhm_px=4.0)
        assert r is not None
        assert r["target_found"] is False

    def test_scattered_shifts_mean_wrong_orientation(self):
        snaps = [(0.0, 0.0), (12.0, -3.0), (-11.0, 9.0), (2.0, 13.0)]
        r = _pointing_wcs_untrusted(snaps, fwhm_px=4.0)
        assert r is not None
        assert r["spread_px"] > 8
        assert "orientation" in r["why"]

    def test_not_an_empty_field_rejection(self):
        """A wrong pointing WCS is not an empty field: re-centring the mount
        would not fix it, so it must not trigger recenter-and-retry."""
        assert "pointing_wcs_untrusted" not in photometry.EMPTY_FIELD_REASON_CODES


def _rotate_header_wcs(path: str, degrees: float) -> None:
    with fits.open(path, mode="update") as hdul:
        hdr = hdul[0].header
        cd = np.array([[hdr["CD1_1"], hdr["CD1_2"]],
                       [hdr["CD2_1"], hdr["CD2_2"]]], dtype=float)
        t = math.radians(degrees)
        rot = np.array([[math.cos(t), -math.sin(t)],
                        [math.sin(t), math.cos(t)]])
        cd = cd @ rot
        hdr["CD1_1"], hdr["CD1_2"] = float(cd[0, 0]), float(cd[0, 1])
        hdr["CD2_1"], hdr["CD2_2"] = float(cd[1, 0]), float(cd[1, 1])


def _has_cd(path: str) -> bool:
    with fits.open(path) as hdul:
        return all(k in hdul[0].header for k in ("CD1_1", "CD1_2", "CD2_1", "CD2_2"))


def test_pointing_wcs_with_wrong_orientation_is_rejected(tmp_path, monkeypatch):
    scene = make_scene(str(tmp_path), seed=6)
    if not _has_cd(scene.fits_path):
        pytest.skip("synthetic scene writes no CD matrix")
    _rotate_header_wcs(scene.fits_path, 25.0)
    monkeypatch.setattr(photometry, "_ensure_wcs", lambda *a, **k: "pointing")
    res, rej = run_pipeline_ex(scene.fits_path, scene.config())
    assert res is None
    assert rej["reason_code"] == "pointing_wcs_untrusted"
    assert rej["stage"] == "wcs"
    assert "pointing-only WCS cannot be trusted" in rej["message"]
    assert rej["detail"]["wcs_source"] == "pointing"


def test_pointing_wcs_off_by_a_translation_still_measures(tmp_path, monkeypatch):
    """The ordinary Seestar case: right orientation, pointing off by ~10 px."""
    scene = make_scene(str(tmp_path), seed=6, wcs_offset_px=(6.0, -8.0))
    monkeypatch.setattr(photometry, "_ensure_wcs", lambda *a, **k: "pointing")
    res, rej = run_pipeline_ex(scene.fits_path, scene.config())
    assert rej is None, rej
    assert abs(res["magnitude"] - scene.target_mag) < max(
        3 * res["uncertainty"], 0.05)
