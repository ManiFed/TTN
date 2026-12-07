"""Issue #202: a frame with no light must be reported as such."""

import sys

import numpy as np
import pytest
from astropy.io import fits

from alpaca.platesolve import BlankFrameError, center_on_target_device
from src.blank_frame import inspect_frame
from src.photometry import run_pipeline_ex

HOT = [(30, 40), (100, 200), (150, 60), (200, 220), (220, 31), (77, 91), (180, 150)]


def _noise(seed=1):
    return np.random.default_rng(seed).normal(592, 40, (256, 256)).astype(np.float32)


def _blank(seed=1):
    data = _noise(seed)
    for y, x in HOT:
        data[y, x] = 7000
    return data


def _starry(n=12, peak=1500.0, fwhm=3.0):
    data = _blank()
    yy, xx = np.mgrid[0:256, 0:256]
    sigma = fwhm / 2.355
    for y, x in np.random.default_rng(2).uniform(20, 236, (n, 2)):
        data += peak * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma ** 2))
    return data


def test_flat_noise_with_hot_pixels_is_blank():
    report = inspect_frame(_blank(), exposure_s=10)
    assert report["reason_code"] == "no_light_reaching_sensor"
    assert report["star_count"] <= 2
    assert report["hot_pixel_count"] == len(HOT)


@pytest.mark.parametrize("kwargs", [
    {}, {"n": 4}, {"peak": 600.0}, {"fwhm": 2.0}, {"fwhm": 8.0},
])
def test_frames_with_stars_are_not_blank(kwargs):
    assert inspect_frame(_starry(**kwargs), exposure_s=10) is None


def test_short_or_washed_out_frames_are_not_judged():
    assert inspect_frame(_blank(), exposure_s=0.5) is None
    assert inspect_frame(np.full((256, 256), 60000.0), 10, full_scale=65535) is None


def test_pipeline_rejects_before_plate_solving(tmp_path, monkeypatch):
    def no_solve(*a, **k):
        raise AssertionError("plate solver must not run on a blank frame")

    monkeypatch.setattr("src.photometry._ensure_wcs", no_solve)
    path = tmp_path / "blank.fits"
    header = fits.Header({"OBJECT": "SU Per", "RA": 35.5, "DEC": 56.6,
                          "EXPTIME": 10.0})
    fits.PrimaryHDU(_blank(), header).writeto(path)

    result, rejection = run_pipeline_ex(str(path), {"photometry": {}})

    assert result is None
    assert rejection["reason_code"] == "no_light_reaching_sensor"
    assert rejection["target_name"] == "SU Per"


def test_centering_stops_without_solving(monkeypatch):
    class Scope:
        def slew_to_coordinates(self, ra, dec):
            pass

    class Camera:
        def expose(self, *a, **k):
            pass

        def image_array(self):
            return _blank()

    def no_solve(*a, **k):
        raise AssertionError("plate solver must not run on a blank frame")

    monkeypatch.setattr("alpaca.platesolve.solve_image_array", no_solve)
    with pytest.raises(BlankFrameError, match="no_light_reaching_sensor"):
        center_on_target_device(Scope(), Camera(), 35.5, 56.6,
                                exposure_s=3, settle_s=0,
                                solver_path=sys.executable)


def test_capture_sets_and_clears_the_status_flag(tmp_path, monkeypatch):
    from src import dashboard

    frames = [_blank(), _starry()]

    class Camera:
        def image_array(self):
            return frames.pop(0)

        def ccd_temperature(self):
            return 10.0

    monkeypatch.setattr(dashboard, "_cam", Camera())
    monkeypatch.setitem(dashboard._state["telescope"], "arm_state", 1)
    monkeypatch.setitem(dashboard._state["camera"], "blank_frame", None)

    dashboard._capture_image(str(tmp_path / "a.fits"), exp_dur=10, target="SU Per")
    flag = dashboard.app.test_client().get("/api/status").get_json()["camera"]["blank_frame"]
    assert flag["reason_code"] == "no_light_reaching_sensor"
    assert flag["arm_state"] == 1
    assert flag["fits_file"] == "a.fits"

    dashboard._capture_image(str(tmp_path / "b.fits"), exp_dur=10, target="SU Per")
    assert dashboard._state["camera"]["blank_frame"] is None


@pytest.mark.parametrize("path", ["capture", "centering"])
def test_saturated_frame_is_not_called_blank(path, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from src import dashboard

    class Camera:
        _c = SimpleNamespace(_get={"maxadu": 65535}.__getitem__)

        def expose(self, *a, **k):
            pass

        def image_array(self):
            return np.full((256, 256), 65535.0)

        def ccd_temperature(self):
            return 10.0

    if path == "capture":
        monkeypatch.setattr(dashboard, "_cam", Camera())
        monkeypatch.setitem(dashboard._state["camera"], "blank_frame", None)
        dashboard._capture_image(str(tmp_path / "s.fits"), exp_dur=10)
        assert dashboard._state["camera"]["blank_frame"] is None
        return

    solved = []
    monkeypatch.setattr("alpaca.platesolve.solve_image_array",
                        lambda *a, **k: solved.append(1) or (35.5, 56.6))
    scope = SimpleNamespace(slew_to_coordinates=lambda ra, dec: None)
    center_on_target_device(scope, Camera(), 35.5, 56.6, exposure_s=3,
                            settle_s=0, solver_path=sys.executable)
    assert solved
