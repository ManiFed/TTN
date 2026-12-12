"""The star-shape check reads stars, not hot pixels (#261, #262).

A Seestar frame's brightest single pixels are hot pixels. The first version
of the check measured the brightest peaks one by one, so it measured hot
pixels plus noise: still frames from a tracking mount read as trailed (up to
2.75 in a simulated night) and the warning fired on a healthy night. These
frames come from the simulator, which draws the sensor's hot pixels.
"""

import time
from unittest.mock import patch

import numpy as np
import pytest
from astropy.io import fits

import src.dashboard as dash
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


def test_sim_frames_have_hot_pixels(tmp_path):
    """The premise: the brightest pixels in a still frame stand alone."""
    data = fits.getdata(_frame(tmp_path / "s.fits", *FIELDS[0], 10.0, 0, 1)).astype(float)
    y, x = np.unravel_index(np.argmax(data), data.shape)
    around = data[y - 1:y + 2, x - 1:x + 2].copy()
    around[1, 1] = np.median(data)
    assert data[y, x] - np.median(data) > 20 * (around.max() - np.median(data))


@pytest.mark.parametrize("exposure_s", [4.0, 10.0])
@pytest.mark.parametrize("i", range(len(FIELDS)))
def test_still_frame_with_hot_pixels_reads_round(tmp_path, i, exposure_s):
    path = _frame(tmp_path / "still.fits", *FIELDS[i], exposure_s, 0, i + 1)
    assert phot._median_star_elongation(path) < 1.2


@pytest.mark.parametrize("exposure_s,trail_px", [(2.0, 6), (4.0, 20), (10.0, 90)])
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


def test_first_warning_fires_soon_after_boot(tmp_path):
    """monotonic() counts from boot: the first warning must not wait 10 min."""
    path = _frame(tmp_path / "t.fits", *FIELDS[0], 4.0, 20, 1)
    with dash._state_lock:
        dash._state["telescope"]["tracking"] = True
    with patch.object(dash, "_trail_last_event_mono", None), \
            patch.object(dash.time, "monotonic", return_value=120.0), \
            patch.object(dash._telemetry, "event") as event:
        out = dash._check_frame_trailing(path)
    assert out and out["trailed"]
    assert event.call_count == 1
    assert event.call_args.args[0] == "stars_trailing_while_tracking"
