"""A frame of trailed stars is not a frame with no light.

With the mount not tracking, each star smears into a long faint line. No
pixel stands out and nothing looks round, so the blank-frame check used to
report "no light reaching the sensor" and send the operator to the lens cap.
"""

import numpy as np
import pytest

from sim.observatory import render as R
from sim.observatory.sky import SkyModel
from src.blank_frame import inspect_frame

PROFILE = R.CameraProfile()
SKY = SkyModel(seed=1)
SIDEREAL_DEG_PER_S = 15.0 / 3600.0

# Fields where the old check called an untracked 3 s centering frame "no
# light" (4 of these 6), found by sampling random fields in the simulator.
FIELDS = [(19.4, 8.3), (19.4, -6.5), (250.0, 45.0), (120.0, 10.0),
          (300.0, -25.0), (60.0, 60.0)]


def _frame(ra, dec, exposure_s=3.0, tracking=True, seed=7, light=True):
    drift = 0.0 if tracking else exposure_s * SIDEREAL_DEG_PER_S / np.cos(np.radians(dec))
    samples = 1 if tracking else 25
    pts = [R.Pointing(ra + drift * i / max(samples - 1, 1), dec, 30.0)
           for i in range(samples)]
    stars = SKY.stars_in_cone(ra, dec, PROFILE.half_diagonal_deg + 0.5)
    cond = R.Conditions(exposure_s=exposure_s, seed=seed, light=light)
    return R.render_frame(PROFILE, pts, stars, cond)


@pytest.mark.parametrize("ra,dec", FIELDS)
def test_untracked_centering_frame_is_not_called_blank(ra, dec):
    assert inspect_frame(_frame(ra, dec, tracking=False), exposure_s=3.0) is None


@pytest.mark.parametrize("ra,dec", FIELDS[:2])
def test_untracked_science_frame_is_not_called_blank(ra, dec):
    data = _frame(ra, dec, exposure_s=10.0, tracking=False)
    assert inspect_frame(data, exposure_s=10.0) is None


def test_dark_frame_is_still_blank():
    report = inspect_frame(_frame(19.4, 8.3, exposure_s=10.0, light=False), exposure_s=10.0)
    assert report and report["reason_code"] == "no_light_reaching_sensor"


def _capped(seed, glow=False):
    rng = np.random.default_rng(seed)
    data = rng.normal(200, 2.35, (1920, 1080)).astype(np.float32)
    for y, x in rng.integers(10, 1070, (25, 2)):
        data[y, x] = 4000          # isolated hot pixels
    if glow:                       # amp glow in two corners
        yy, xx = np.mgrid[0:1920, 0:1080]
        data += 6 * np.exp(-(yy ** 2 + xx ** 2) / (2 * 150 ** 2))
        data += 6 * np.exp(-((yy - 1919) ** 2 + (xx - 1079) ** 2) / (2 * 150 ** 2))
    return data


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("glow", [False, True])
def test_capped_sensor_is_still_blank(seed, glow):
    report = inspect_frame(_capped(seed, glow), exposure_s=10.0)
    assert report and report["reason_code"] == "no_light_reaching_sensor"


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("offset", [0, 3])
def test_capped_sensor_with_bias_bands_is_still_blank(axis, offset):
    data = np.random.default_rng(20261206).normal(100, 2.3, (1024, 1024)).astype(np.float32)
    for start in (128, 512, 896):
        band = slice(start + offset, start + offset + 8)
        if axis == 0:
            data[:, band] += 2.0   # column bias bands
        else:
            data[band, :] += 2.0   # row bias bands
    report = inspect_frame(data, exposure_s=10.0)
    assert report and report["reason_code"] == "no_light_reaching_sensor"
