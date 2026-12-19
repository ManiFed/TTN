"""Issue #339: a pointing_model_off rejection must say where the frame solved."""
import numpy as np
import pytest
from astropy.io import fits

import src.photometry as phot
from src.photometry import _mount_sync_hint


def test_hint_gives_the_solved_position_and_the_override():
    hint = _mount_sync_hint({"solved_ra_hours": 1.5, "solved_dec_deg": -9.7}, 51.4)
    assert "ra_hours=1.5, dec_deg=-9.7, confirm=true, allow_large_offset=true" in hint


def test_small_offset_does_not_ask_for_the_override():
    hint = _mount_sync_hint({"solved_ra_hours": 1.5, "solved_dec_deg": 40.0}, 2.0)
    assert "node_mount_sync" in hint and "allow_large_offset" not in hint


def test_no_measured_position_gives_no_hint():
    assert _mount_sync_hint({}, 51.4) == ""


def test_rejection_reports_the_solved_position(tmp_path, monkeypatch):
    # The frame solves 50 degrees south of the requested target.
    header = fits.Header()
    header.update({
        "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN",
        "CRVAL1": 16.0, "CRVAL2": -9.0, "CRPIX1": 100.0, "CRPIX2": 100.0,
        "CDELT1": -0.001, "CDELT2": 0.001, "OBJECT": "RX And",
        "RA": 16.0, "DEC": 41.0,
    })
    path = str(tmp_path / "frame.fits")
    data = np.random.default_rng(0).normal(500, 5, (200, 200))
    fits.PrimaryHDU(data.astype(np.float32), header).writeto(path)
    monkeypatch.setattr(phot, "_ensure_wcs", lambda *a, **k: "solved_astap")

    measurement, rejection = phot.run_pipeline_ex(path, {"photometry": {
        "target": {"ra_deg": 16.0, "dec_deg": 41.0}}})

    assert measurement is None
    assert rejection["reason_code"] == "pointing_model_off"
    detail = rejection["detail"]
    assert detail["solved_ra_hours"] == pytest.approx(16.0 / 15.0, abs=1e-3)
    assert detail["solved_dec_deg"] == pytest.approx(-9.0, abs=0.01)
    assert f"dec_deg={detail['solved_dec_deg']}" in rejection["message"]
    assert "allow_large_offset=true" in rejection["message"]
