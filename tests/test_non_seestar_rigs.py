"""Raw-frame and spec handling for ALPACA rigs that are not a Seestar."""

import numpy as np

from src import telescope_specs as ts


class _Dev:
    def __init__(self, **props):
        self._c = self
        self.props = props

    def _get(self, name):
        return self.props[name]


class _Cam(_Dev):
    def __init__(self, pixel_um, **props):
        super().__init__(**props)
        self.pixel_um = pixel_um

    def pixel_size_x(self):
        return self.pixel_um


def test_bayer_luminance_removes_checkerboard_and_keeps_shape():
    mosaic = np.tile(np.array([[100.0, 200.0], [200.0, 400.0]]), (4, 5))
    out = ts.bayer_luminance(mosaic)
    assert out.shape == mosaic.shape
    assert np.allclose(out, 225.0)


def test_bayer_luminance_does_not_average_away_clipping():
    raw = np.full((6, 6), 100.0)
    raw[2, 2] = 4095.0
    assert ts.bayer_luminance(raw, 4095).max() == 4095


def test_sensor_type_detection():
    assert ts.is_bayer_camera(_Dev(sensortype=2))
    assert not ts.is_bayer_camera(_Dev(sensortype=0))
    assert not ts.is_bayer_camera(_Dev())


def test_equatorial_mount_is_read_from_device():
    scope = _Dev(aperturediameter=0.2, focallength=2.0, alignmentmode=2)
    assert ts.detect_telescope_specs(scope, None)["mount_type"] == "equatorial"


def test_seestar_optics_not_borrowed_by_a_different_camera():
    out = ts.detect_telescope_specs(
        None, _Cam(3.76, cameraxsize=6248, cameraysize=4176), "ZWO Seestar S50")
    assert out["catalog_mismatch"]
    assert out["aperture_mm"] == 0
    assert "pixel_scale_arcsec" not in out


def test_real_seestar_keeps_catalog_optics():
    out = ts.detect_telescope_specs(
        None, _Cam(2.9, cameraxsize=1080, cameraysize=1920), "ZWO Seestar S50")
    assert "catalog_mismatch" not in out
    assert out["aperture_mm"] == 50
