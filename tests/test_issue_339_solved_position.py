"""Issue #339: a pointing_model_off rejection must say where the frame solved."""
import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

import src.dashboard as dashboard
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


def _off_target_frame(tmp_path):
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
    return path


def test_rejection_reports_the_solved_position(tmp_path, monkeypatch):
    path = _off_target_frame(tmp_path)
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


@pytest.mark.parametrize("rotation,mirrored", [(0.0, False), (137.0, False),
                                               (250.0, True)])
def test_orientation_from_solved_wcs(rotation, mirrored):
    """Issue #344: rotation, scale and parity come from the solved WCS."""
    t = np.radians(rotation)
    scale = 2.4 / 3600.0
    east_of_y = 1.0 if mirrored else -1.0
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    wcs.wcs.crval = [16.0, -9.0]
    wcs.wcs.crpix = [101.0, 101.0]
    # Columns: (east, north) sky step for one pixel in x, then in y.
    wcs.wcs.cd = scale * np.array([[east_of_y * np.cos(t), np.sin(t)],
                                   [-east_of_y * np.sin(t), np.cos(t)]])

    got = phot._solved_orientation(wcs, 100.0, 100.0)

    assert got["field_rotation_deg"] == pytest.approx(rotation, abs=0.05)
    assert got["pixel_scale_arcsec"] == pytest.approx(2.4, abs=0.001)
    assert got["mirrored"] is mirrored


@pytest.mark.parametrize("override", [{}, {"name": "RX And"}])
def test_orientation_reaches_node_photometry(tmp_path, monkeypatch, override):
    """Issue #344: both rejection paths deliver it to /api/photometry."""
    path = _off_target_frame(tmp_path)
    monkeypatch.setattr(phot, "_ensure_wcs", lambda *a, **k: "solved_astap")
    monkeypatch.setattr(phot, "_gather_comparison_stars", lambda *a, **k: [])

    _, rejection = phot.run_pipeline_ex(path, {"photometry": {
        "target": {"ra_deg": 16.0, "dec_deg": 41.0, **override}}})
    assert rejection["reason_code"] == "pointing_model_off"
    assert ("vsp_id" in rejection["detail"]) is bool(override)

    monkeypatch.setitem(dashboard._state["photometry"], "last_rejection",
                        rejection)
    detail = (dashboard.app.test_client().get("/api/photometry")
              .get_json()["last_rejection"]["detail"])
    assert detail["field_rotation_deg"] == pytest.approx(0.0, abs=0.05)
    assert detail["pixel_scale_arcsec"] == pytest.approx(3.6, abs=0.01)
    assert detail["mirrored"] is False
