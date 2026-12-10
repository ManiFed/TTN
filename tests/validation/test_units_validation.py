#!/usr/bin/env python3
"""
Component-level validation of the photometry pipeline's numerical building
blocks: the aperture noise model, FWHM estimation, BJD timing, and airmass.

All offline and deterministic.  Run:  pytest tests/validation -q
"""

import math
import warnings

import numpy as np
import pytest
from astropy.io import fits

import src.photometry as P
from tests.validation.synthimg import make_scene, _render_star

warnings.filterwarnings("ignore")


# ── Aperture photometry noise model ────────────────────────────────────────────

def _single_star_frame(flux=50000.0, fwhm=4.0, sky=200.0, shape=(120, 120),
                       seed=None, gain=1.0, read_noise=5.0):
    img = np.full(shape, sky, dtype=np.float64)
    _render_star(img, 60.0, 60.0, flux, fwhm / 2.355)
    if seed is not None:
        rng = np.random.default_rng(seed)
        img = rng.poisson(np.maximum(img * gain, 0)).astype(float) / gain
        img += rng.normal(0, read_noise / gain, size=shape)
    return img.astype(np.float32)


def test_flux_recovery_noise_free():
    """With no noise, the aperture sum recovers ≥99.8% of a Gaussian star's
    flux at r = 2.5×FWHM (aperture-loss check)."""
    flux = 50000.0
    img = _single_star_frame(flux=flux)
    fluxes, errs = P._aperture_photometry(
        img, [(60.0, 60.0)], ap_radius=10.0, ann_inner=16.0, ann_outer=24.0)
    assert fluxes is not None
    assert abs(fluxes[0] - flux) / flux < 0.002


def test_error_model_matches_ccd_equation():
    """The reported flux error must match the analytic CCD equation."""
    flux, sky, gain, rn, r = 50000.0, 200.0, 0.8, 5.0, 10.0
    img = _single_star_frame(flux=flux, sky=sky)
    fluxes, errs = P._aperture_photometry(
        img, [(60.0, 60.0)], ap_radius=r, ann_inner=16.0, ann_outer=24.0,
        read_noise=rn, gain=gain)
    area = math.pi * r * r
    expected = math.sqrt((fluxes[0] + area * sky) / gain + area * (rn / gain) ** 2)
    assert abs(errs[0] - expected) / expected < 0.05


def test_error_grows_with_sky_background():
    imgs = [_single_star_frame(sky=s) for s in (50.0, 2000.0)]
    errs = []
    for img in imgs:
        f, e = P._aperture_photometry(img, [(60.0, 60.0)], 10.0, 16.0, 24.0)
        errs.append(e[0])
    assert errs[1] > 3 * errs[0]


def test_empirical_flux_scatter_matches_reported_error():
    """Monte-Carlo: the scatter of measured fluxes over noise realisations
    must agree with the reported error within 25%."""
    flux = 20000.0
    measured, reported = [], []
    for seed in range(40):
        img = _single_star_frame(flux=flux, seed=seed)
        f, e = P._aperture_photometry(img, [(60.0, 60.0)], 8.0, 16.0, 24.0)
        measured.append(f[0])
        reported.append(e[0])
    empirical = float(np.std(measured))
    assert abs(np.mean(measured) - flux) / flux < 0.01
    assert 0.75 < empirical / float(np.mean(reported)) < 1.25


def test_bias_offset_does_not_inflate_error():
    """An uncalibrated frame's bias offset adds no photon noise.

    Under a dark sky most of the annulus level is the camera's offset (here
    200 ADU over a 6 ADU sky). The reported error must still match the real
    scatter, not count the offset as sky photons: before the annulus-scatter
    term it came out about four times too large, and good comparison stars
    fell below the SNR cut.
    """
    flux, pedestal, sky, rn = 1500.0, 200.0, 6.0, 2.0
    measured, reported = [], []
    for seed in range(40):
        img = _single_star_frame(flux=flux, sky=sky, seed=seed, read_noise=rn)
        f, e = P._aperture_photometry(img + pedestal, [(60.0, 60.0)], 6.0, 12.0, 18.0,
                                      read_noise=rn)
        measured.append(f[0])
        reported.append(e[0])
    empirical = float(np.std(measured))
    assert abs(np.mean(measured) - flux) / flux < 0.02
    assert 0.75 < empirical / float(np.mean(reported)) < 1.25


def test_bayer_smoothed_error_matches_scatter():
    """Colour frames are smoothed by bayer_luminance before photometry.

    The overlapping 2x2 mean cuts the per-pixel scatter about 4x but leaves
    the noise of an aperture sum where it was, so the annulus scatter has to
    be scaled back up or the reported error comes out about half the real
    one. Same dark, bias-dominated frame as above with a fainter star, so
    the sky term dominates, run through the mosaic smoothing the pipeline
    applies to a BAYERPAT frame. The smoothed star sits half a pixel up and
    left of the raw one.
    """
    from src.telescope_specs import bayer_luminance

    flux, pedestal, sky, rn = 600.0, 200.0, 6.0, 2.0
    measured, reported = [], []
    for seed in range(200):
        img = _single_star_frame(flux=flux, sky=sky, seed=seed, read_noise=rn)
        smoothed = bayer_luminance(img + pedestal)
        f, e = P._aperture_photometry(smoothed, [(59.5, 59.5)], 6.0, 12.0, 18.0,
                                      read_noise=rn, bayer_smoothed=True)
        measured.append(f[0])
        reported.append(e[0])
    empirical = float(np.std(measured))
    assert abs(np.mean(measured) - flux) / flux < 0.03
    assert 0.75 < empirical / float(np.mean(reported)) < 1.25


@pytest.mark.parametrize("radius", [2.0, 4.0, 6.0, 10.0])
def test_bayer_sum_variance_factor_matches_simulation(radius):
    from src.telescope_specs import bayer_luminance

    rng = np.random.default_rng(int(radius * 10))
    yy, xx = np.mgrid[:48, :48]
    ap = np.hypot(xx - 24, yy - 24) <= radius
    sums, pix_var = [], []
    for _ in range(600):
        sm = bayer_luminance(rng.normal(0.0, 1.0, (48, 48)))
        sums.append(float(sm[ap].sum()))
        pix_var.append(float(np.var(sm[4:44, 4:44])))
    expected = float(np.var(sums)) / (ap.sum() * float(np.mean(pix_var)))
    got = P._bayer_sum_variance_factor(radius)
    assert abs(got - expected) / expected < 0.15, (got, expected)


# ── FWHM estimation ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("true_fwhm", [2.5, 4.0, 6.0, 8.0])
def test_fwhm_estimate_tracks_truth(tmp_path, true_fwhm):
    scene = make_scene(str(tmp_path), name=f"fwhm{true_fwhm}", seed=30,
                       fwhm_px=true_fwhm)
    data = fits.getdata(scene.fits_path).astype(float)
    est = P._estimate_fwhm(data, fallback_px=4.0)
    assert abs(est - true_fwhm) / true_fwhm < 0.15, (
        f"FWHM {est:.2f} vs truth {true_fwhm}"
    )


def test_fwhm_fallback_on_empty_frame():
    rng = np.random.default_rng(0)
    noise = rng.normal(100.0, 5.0, size=(200, 200)).astype(np.float32)
    assert P._estimate_fwhm(noise, fallback_px=3.7) == 3.7


# ── BJD timing ─────────────────────────────────────────────────────────────────

_SITE = {"observatory": {"latitude": 40.0, "longitude": -105.0, "elevation": 1600},
         "safety": {"observer": {"latitude": 40.0, "longitude": -105.0}}}


def test_bjd_midpoint_shift_equals_half_exposure():
    hdr_short = {"DATE-OBS": "2026-01-15T06:30:00", "EXPTIME": 0.001}
    hdr_long  = {"DATE-OBS": "2026-01-15T06:30:00", "EXPTIME": 600.0}
    b0, p0 = P._compute_bjd_ex(hdr_short, 150.0, 20.0, _SITE)
    b1, p1 = P._compute_bjd_ex(hdr_long, 150.0, 20.0, _SITE)
    shift_s = (b1 - b0) * 86400.0
    assert abs(shift_s - 300.0) < 1.0
    assert p1["time_ref"] == "mid_exposure"
    assert p1["exptime_s"] == 600.0


def test_bjd_midpoint_correction_can_be_disabled():
    hdr = {"DATE-OBS": "2026-01-15T06:30:00", "EXPTIME": 600.0}
    cfg = dict(_SITE, photometry={"bjd_midpoint_correction": False})
    bjd, prov = P._compute_bjd_ex(hdr, 150.0, 20.0, cfg)
    assert prov["time_ref"] == "exposure_start"
    bjd_on, _ = P._compute_bjd_ex(hdr, 150.0, 20.0, _SITE)
    assert abs((bjd_on - bjd) * 86400.0 - 300.0) < 1.0


def test_bjd_includes_barycentric_roemer_term():
    """BJD − JD(UTC) must equal TDB−UTC plus a Rømer term ≤ ±8.5 min, and match
    an independent astropy computation to sub-second precision."""
    from astropy.time import Time
    from astropy.coordinates import SkyCoord, EarthLocation
    import astropy.units as u

    hdr = {"DATE-OBS": "2026-03-21T04:00:00", "EXPTIME": 0.001}
    ra, dec = 200.0, -10.0
    bjd, prov = P._compute_bjd_ex(hdr, ra, dec, _SITE)
    assert prov["barycentric"] is True

    t = Time("2026-03-21T04:00:00", scale="utc")
    loc = EarthLocation(lat=40.0 * u.deg, lon=-105.0 * u.deg, height=1600 * u.m)
    ltt = t.light_travel_time(SkyCoord(ra=ra * u.deg, dec=dec * u.deg),
                              kind="barycentric", location=loc)
    expected = (t.tdb + ltt).jd
    assert abs(bjd - expected) * 86400.0 < 1.0
    assert abs(ltt.to_value("min")) < 8.5


def test_hjd_accompanies_bjd_and_differs_by_the_timescale_offset():
    """AAVSO takes HJD, the pipeline works in BJD_TDB. The provenance must carry
    a real HJD_UTC — offset by TDB−UTC (~69 s) plus the bary/helio difference —
    not the BJD under a different name."""
    hdr = {"DATE-OBS": "2026-03-21T04:00:00", "EXPTIME": 0.001}
    bjd, prov = P._compute_bjd_ex(hdr, 200.0, -10.0, _SITE)
    hjd = prov["hjd_utc"]
    assert hjd is not None
    delta_s = (bjd - hjd) * 86400.0
    assert 60.0 < delta_s < 80.0, f"BJD−HJD = {delta_s:.1f} s"


def test_hjd_from_bjd_inversion_round_trips():
    """Converting an archived BJD_TDB back to HJD_UTC must land on the value the
    pipeline would have computed directly."""
    from src.timescales import hjd_utc_from_bjd_tdb

    hdr = {"DATE-OBS": "2026-07-30T05:12:33", "EXPTIME": 120.0}
    ra, dec = 126.30492, 73.11086          # Z Cam
    bjd, prov = P._compute_bjd_ex(hdr, ra, dec, _SITE)
    recovered = hjd_utc_from_bjd_tdb(bjd, ra, dec)
    # Geocentric inversion vs the site-aware direct value: the observer term is
    # ≤21 ms, so anything above a tenth of a second means the maths is wrong.
    assert abs(recovered - prov["hjd_utc"]) * 86400.0 < 0.1


@pytest.mark.parametrize("date_obs", [
    "2026-01-15T06:30:00",
    "2026-01-15T06:30:00.123",
    "2026-01-15T06:30:00Z",
    "2026-01-15 06:30:00",
])
def test_bjd_dateobs_format_tolerance(date_obs):
    hdr = {"DATE-OBS": date_obs, "EXPTIME": 10.0}
    bjd, prov = P._compute_bjd_ex(hdr, 150.0, 20.0, _SITE)
    assert 2461055.0 < bjd < 2461056.0   # JD of 2026-01-15
    assert prov["time_ref"] == "mid_exposure"


# ── Airmass ────────────────────────────────────────────────────────────────────

def test_airmass_header_priority():
    assert P._compute_airmass({"AIRMASS": 1.234}, _SITE) == pytest.approx(1.234)


def test_airmass_computed_from_geometry_is_physical():
    hdr = {"RA": 150.0, "DEC": 20.0, "DATE-OBS": "2026-01-15T06:30:00"}
    am = P._compute_airmass(hdr, _SITE)
    assert 1.0 <= am <= 5.8


def test_airmass_fallback_without_observer():
    hdr = {"RA": 150.0, "DEC": 20.0, "DATE-OBS": "2026-01-15T06:30:00"}
    assert P._compute_airmass(hdr, {}) is None
    value, provenance = P._compute_airmass_ex(hdr, {})
    assert value is None
    assert provenance == {
        "source": "unknown",
        "known": False,
        "reason": "observer_location_not_configured",
    }


def test_blend_detector_finds_bright_neighbour():
    yy, xx = np.mgrid[:80, :80]
    image = np.full((80, 80), 100.0)
    image += 1000 * np.exp(-((xx - 40) ** 2 + (yy - 40) ** 2) / (2 * 2.0 ** 2))
    image += 400 * np.exp(-((xx - 48) ** 2 + (yy - 40) ** 2) / (2 * 2.0 ** 2))
    assert P._source_has_bright_neighbour(image, 40, 40, 4.7, 100, 2)


def test_blend_detector_accepts_isolated_psf():
    yy, xx = np.mgrid[:80, :80]
    image = np.full((80, 80), 100.0)
    image += 1000 * np.exp(-((xx - 40) ** 2 + (yy - 40) ** 2) / (2 * 2.0 ** 2))
    assert not P._source_has_bright_neighbour(image, 40, 40, 4.7, 100, 2)


# ── Offline file catalog backend ───────────────────────────────────────────────

def test_file_catalog_radius_and_mag_filters(tmp_path):
    import json
    path = tmp_path / "cat.json"
    entries = [
        {"ra_deg": 150.0, "dec_deg": 20.0, "mag_v": 12.0, "auid": "A"},
        {"ra_deg": 150.0, "dec_deg": 20.1, "mag_v": 16.5, "auid": "B"},  # too faint
        {"ra_deg": 155.0, "dec_deg": 25.0, "mag_v": 12.0, "auid": "C"},  # too far
        {"ra_deg": "bad", "dec_deg": 20.0, "mag_v": 12.0, "auid": "D"},  # malformed
    ]
    path.write_text(json.dumps(entries))
    out = P._get_comparison_stars_file(str(path), 150.0, 20.0, 0.5, 15.0)
    assert [s["auid"] for s in out] == ["A"]
    assert out[0]["source"] == "file"
    assert out[0]["mag_err"] == 0.05


def test_file_catalog_missing_file_returns_empty():
    assert P._get_comparison_stars_file("/nonexistent.json", 150.0, 20.0, 0.5, 15.0) == []
