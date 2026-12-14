"""Issue #262/#269: ASTAP must solve the luminance of a Bayer mosaic.

Starfront 2026-12-11: W And 30 s frames with hundreds of stars came back
"No solution found!" from ASTAP because NodeAgent hands it the raw RGGB mosaic
(BAYERPAT), then photometry fell back to a pointing WCS from a mount that was
~2 deg off and failed with too_few_comparison_stars.
"""
import os
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

import src.photometry as phot
from alpaca import platesolve

RA, DEC = 34.367, 44.305  # W And


def _mosaic(path, bayer=True, mount_ra=31.62, mount_dec=44.211):
    rng = np.random.default_rng(1)
    data = rng.normal(500, 5, (108, 192)).astype(np.float32)
    data[0::2, 0::2] *= 1.6  # RGGB checkerboard
    hdr = fits.Header()
    hdr["OBJECT"] = "W And"
    hdr["RA"] = mount_ra   # mount-reported pointing, ~2 deg off true sky
    hdr["DEC"] = mount_dec
    hdr["SATURATE"] = 65535
    if bayer:
        hdr["BAYERPAT"] = "CFA"
    fits.PrimaryHDU(data, header=hdr).writeto(path, overwrite=True)
    return str(path)


def _write_tan(path, ra=RA, dec=DEC):
    with fits.open(path, mode="update") as hdul:
        h = hdul[0].header
        h["CTYPE1"], h["CTYPE2"] = "RA---TAN", "DEC--TAN"
        h["CRVAL1"], h["CRVAL2"] = ra, dec
        h["CRPIX1"], h["CRPIX2"] = 96.5, 54.5
        h["CD1_1"], h["CD1_2"] = -2.393 / 3600, 0.0
        h["CD2_1"], h["CD2_2"] = 0.0, 2.393 / 3600
        h["PLTSOLVD"] = True


@pytest.fixture
def astap(monkeypatch):
    """Fake ASTAP: records each -f file's header/data, solves only mono input."""
    seen = []

    def run(cmd, **kwargs):
        path = cmd[cmd.index("-f") + 1]
        with fits.open(path) as hdul:
            hdr, data = hdul[0].header.copy(), hdul[0].data.copy()
        seen.append(SimpleNamespace(path=path, header=hdr, data=data, cmd=cmd))
        if hdr.get("BAYERPAT"):
            return SimpleNamespace(returncode=1, stdout="No solution found!", stderr="")
        _write_tan(path)
        return SimpleNamespace(returncode=0, stdout="Solution found", stderr="")

    monkeypatch.setattr(phot.subprocess, "run", run)
    monkeypatch.setattr(phot, "find_databases", lambda: (None, ["d50"]))
    monkeypatch.setattr(phot, "_count_stars", lambda path: 265)
    return seen


def test_bayer_frame_is_solved_from_luminance_and_wcs_copied_back(tmp_path, astap):
    frame = _mosaic(tmp_path / "W And_01.fits")
    result = phot._run_astap(frame, RA, DEC, "astap", 10, fov_deg=0.0718)
    assert result, result.message
    assert len(astap) == 1
    solved_input = astap[0]
    assert solved_input.path != frame
    assert os.path.dirname(solved_input.path) != str(tmp_path)  # not in watched dir
    assert "BAYERPAT" not in solved_input.header
    # No checkerboard left in what ASTAP saw.
    d = solved_input.data[10:90, 10:170]
    assert abs(float(d[0::2, 0::2].mean() - d[1::2, 1::2].mean())) < 5
    with fits.open(frame) as hdul:
        hdr = hdul[0].header
        assert hdr["CTYPE1"] == "RA---TAN"
        assert hdr["CRVAL1"] == pytest.approx(RA)
        assert hdr["PLTSOLVD"] is True
        assert hdr["BAYERPAT"] == "CFA"  # the frame itself is untouched otherwise
        assert hdul[0].data[0, 0] > hdul[0].data[1, 1]  # raw mosaic kept
    assert sorted(os.listdir(tmp_path)) == ["W And_01.fits"]
    assert not os.path.exists(solved_input.path)  # scratch copy removed


def test_ensure_wcs_uses_solve_not_off_pointing_mount(tmp_path, astap):
    """Tonight's failure: without the fix this returned 'pointing' at RA 31.6."""
    frame = _mosaic(tmp_path / "W And_01.fits")
    source = phot._ensure_wcs(frame, RA, DEC, solver="astap", search_radius=10,
                              pixel_scale=2.393)
    assert source == "solved_astap"
    with fits.open(frame) as hdul:
        assert hdul[0].header["CRVAL1"] == pytest.approx(RA)
        assert hdul[0].header.get("BS_WCS") != "pointing"


def test_solve_clears_earlier_pointing_fallback_marker(tmp_path, astap):
    frame = _mosaic(tmp_path / "W And_01.fits")
    with fits.open(frame, mode="update") as hdul:
        hdul[0].header["BS_WCS"] = "pointing"
    assert phot._run_astap(frame, RA, DEC, "astap", 10)
    with fits.open(frame) as hdul:
        assert "BS_WCS" not in hdul[0].header
        assert hdul[0].header["CRVAL1"] == pytest.approx(RA)


def test_failed_luminance_write_removes_scratch_file(tmp_path, monkeypatch):
    frame = _mosaic(tmp_path / "W And_01.fits")
    made = []
    real_mkstemp = phot.tempfile.mkstemp

    def mkstemp(**kw):
        fd, path = real_mkstemp(**kw)
        made.append(path)
        return fd, path

    def boom(self, *a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(phot.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(fits.PrimaryHDU, "writeto", boom)
    assert phot._bayer_luminance_copy(frame) is None
    assert made and not os.path.exists(made[0])


def test_mono_frame_is_solved_in_place(tmp_path, astap):
    frame = _mosaic(tmp_path / "mono.fits", bayer=False)
    assert phot._run_astap(frame, RA, DEC, "astap", 10)
    assert [s.path for s in astap] == [frame]


def test_failed_luminance_solve_reports_and_cleans_up(tmp_path, monkeypatch, astap):
    frame = _mosaic(tmp_path / "W And_01.fits")
    inputs = []

    def fail(cmd, **kw):
        inputs.append(cmd[cmd.index("-f") + 1])
        return SimpleNamespace(returncode=1, stdout="No solution found!", stderr="")

    monkeypatch.setattr(phot.subprocess, "run", fail)
    result = phot._run_astap(frame, RA, DEC, "astap", 10, fov_deg=0.0718)
    assert not result
    assert "No solution found!" in result.message
    assert "luminance" in result.message
    with fits.open(frame) as hdul:
        assert "CTYPE1" not in hdul[0].header
    assert inputs and all(p != frame for p in inputs)
    assert not any(os.path.exists(p) for p in inputs)  # scratch copy removed


def test_centering_solve_tags_bayer_images(monkeypatch, astap):
    image = np.full((192, 108), 500.0, dtype=np.float32)  # ALPACA column-major
    image[0::2, 0::2] *= 1.6
    solved = platesolve.solve_image_array(image, RA, DEC, solver="astap",
                                          solver_path="astap", search_radius=10,
                                          pixel_scale=2.393, bayer=True)
    assert solved is not None
    assert solved[0] == pytest.approx(RA, abs=0.01)
    assert "BAYERPAT" not in astap[-1].header


def test_centering_device_passes_bayer_flag(monkeypatch):
    calls = []

    def fake_solve(image, ra, dec, **kw):
        calls.append(kw)
        return (ra, dec)

    monkeypatch.setattr(platesolve, "solve_image_array", fake_solve)
    monkeypatch.setattr(platesolve, "resolve_solver_path", lambda s, p: "astap")
    monkeypatch.setattr("src.telescope_specs.is_bayer_camera", lambda cam: True)
    captured = {}

    def fake_center(slew_fn, capture_fn, solve_fn, ra, dec, **kw):
        captured["solved"] = solve_fn(None, ra, dec)
        return captured["solved"]

    monkeypatch.setattr(platesolve, "center_on_target", fake_center)
    platesolve.center_on_target_device(object(), object(), RA, DEC, solver="astap")
    assert calls and calls[0].get("bayer") is True


def test_hot_pixels_are_removed_before_luminance_but_stars_stay(tmp_path, astap):
    """Hot pixels spread by the 2x2 luminance mean looked like stars and broke solves."""
    frame = _mosaic(tmp_path / "W And_01.fits")
    with fits.open(frame, mode="update") as hdul:
        d = hdul[0].data
        yy, xx = np.mgrid[0:108, 0:192]
        star = 9000 * np.exp(-((yy - 50) ** 2 + (xx - 90) ** 2) / (2 * 1.5 ** 2))
        d += star.astype(np.float32)
        for y, x in ((20, 30), (21, 31), (70, 140), (90, 11)):
            d[y, x] += 12000
        hdul.flush()
        before = hdul[0].data.copy()
    assert phot._run_astap(frame, RA, DEC, "astap", 10)
    seen = astap[0].data
    for y, x in ((20, 30), (21, 31), (70, 140), (90, 11)):
        assert seen[y, x] < 2000, (y, x, seen[y, x])
    assert seen[50, 90] > 5000  # the real star survives
    with fits.open(frame) as hdul:
        assert np.array_equal(hdul[0].data, before)  # frame itself untouched


def test_compact_star_peaks_survive_hot_pixel_replacement():
    yy, xx = np.mgrid[0:80, 0:80]
    rng = np.random.default_rng(3)
    for sigma in (0.8, 1.0, 1.5):
        img = rng.normal(500, 5, (80, 80)).astype(np.float32)
        img += (6000 * np.exp(-((yy - 40) ** 2 + (xx - 40) ** 2) / (2 * sigma ** 2))).astype(np.float32)
        img[15, 60] += 12000  # hot pixel
        out = phot._replace_hot_pixels(img)
        assert out[40, 40] == img[40, 40], sigma  # star peak untouched
        assert out[15, 60] < 1000  # hot pixel removed
