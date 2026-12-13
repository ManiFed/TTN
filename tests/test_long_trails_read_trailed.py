"""Long trails read as trailed, not as "no reading" (#149, #261, #262).

A mount that does not track at all draws trails of 40-90 px in a 10 s
frame (about 9 px/s on 2026-11-12, 4-5 px/s on 2026-12-10). The per-star
measure isolates each star inside a 21 px window, so a trail longer than
that never isolates and the frame gave no reading: in the simulated
Nov 12 night every frame returned None and the "not actually tracking"
warning never fired. These frames come from the simulator, which also
draws the sensor's hot pixels.
"""

import numpy as np
import pytest
from astropy.io import fits

from sim.observatory import render as R
from sim.observatory.sky import SkyModel
from src import photometry as phot

PROFILE = R.CameraProfile()
SKY = SkyModel(seed=1)
ARCSEC_PER_PX = 2.39
FIELDS = [(80.3, 11.5), (110.9, -3.5), (51.6, -8.5), (250.0, 45.0)]


def _frame(path, ra, dec, exposure_s, trail_px, seed, angle_deg=30.0):
    """A sim frame whose field moves trail_px pixels during the exposure."""
    n = int(trail_px) + 1 if trail_px else 1
    length = trail_px * ARCSEC_PER_PX / 3600.0
    a = np.radians(angle_deg)
    pts = [R.Pointing(ra + length * np.cos(a) * i / max(n - 1, 1) / np.cos(np.radians(dec)),
                      dec + length * np.sin(a) * i / max(n - 1, 1), 30.0)
           for i in range(n)]
    stars = SKY.stars_in_cone(ra, dec, PROFILE.half_diagonal_deg + 0.5)
    data = R.render_frame(PROFILE, pts, stars, R.Conditions(exposure_s=exposure_s, seed=seed))
    fits.writeto(path, np.asarray(data, np.float32),
                 header=fits.Header({"EXPTIME": exposure_s}), overwrite=True)
    return str(path)


@pytest.mark.parametrize("exposure_s", [4.0, 10.0])
@pytest.mark.parametrize("i", range(len(FIELDS)))
def test_still_frame_with_hot_pixels_reads_round(tmp_path, i, exposure_s):
    path = _frame(tmp_path / "still.fits", *FIELDS[i], exposure_s, 0, i + 1)
    assert phot._median_star_elongation(path) < 1.3


@pytest.mark.parametrize("exposure_s,trail_px", [(2.0, 6), (4.0, 20), (10.0, 40), (10.0, 90)])
@pytest.mark.parametrize("i", range(len(FIELDS)))
def test_trailed_frame_with_hot_pixels_reads_trailed(tmp_path, i, exposure_s, trail_px):
    # 4-5 px/s is what the Starfront Seestar trailed at on 2026-12-10 (#261);
    # about 9 px/s on 2026-11-12 (#149).
    path = _frame(tmp_path / "trail.fits", *FIELDS[i], exposure_s, trail_px, i + 1)
    assert phot._median_star_elongation(path) >= phot._TRAILED_ELONGATION


def test_frame_with_no_light_gives_no_reading(tmp_path):
    data = np.random.default_rng(3).normal(200, 2.3, (1920, 1080)).astype(np.float32)
    path = tmp_path / "dark.fits"
    fits.writeto(path, data, header=fits.Header({"EXPTIME": 10.0}))
    assert phot._median_star_elongation(str(path)) is None
