"""
Tests for the simulated Seestar in sim/observatory.

They need numpy and requests only, so they run without the NodeAgent's
astronomy stack. The last group drives the sim with the NodeAgent's own
Alpaca client (alpaca/), which is the point of the simulator.
"""

import math
import subprocess
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pytest
import requests

from sim import skymath
from sim.observatory import fits_lite
from sim.observatory.cli import midnight_longitude
from sim.observatory.devices import ObservatoryConfig
from sim.observatory.errors import (INVALID_OPERATION, INVALID_WHILE_PARKED,
                                    NOT_CONNECTED, NOT_IMPLEMENTED,
                                    SEESTAR_CAPTURE_ACTIVE)
from sim.observatory.mount import MountModel
from sim.observatory.render import (PROFILES, Conditions, Pointing,
                                    frame_wcs_header, pixel_to_sky,
                                    render_frame, sky_to_pixel)
from sim.observatory.server import ObservatoryServer
from sim.observatory.sky import SkyModel
from sim.observatory import solver

S50 = PROFILES["seestar_s50"]


def _overhead(lon: float, dec: float = 45.0, ahead_deg: float = 10.0) -> float:
    """An RA (hours) that is up at ``lon`` right now."""
    lst = skymath.lst_deg(datetime.now(timezone.utc), lon)
    return ((lst + ahead_deg) % 360.0) / 15.0


# ── Sky ───────────────────────────────────────────────────────────────────────

def test_sky_is_deterministic_and_independent_of_mag_limit():
    a = SkyModel(seed=7, mag_limit=15.0).stars_in_cone(120.0, 30.0, 0.8)
    b = SkyModel(seed=7, mag_limit=16.0).stars_in_cone(120.0, 30.0, 0.8, mag_limit=15.0)
    assert len(a["ra"]) > 50
    np.testing.assert_allclose(a["ra"], b["ra"])
    assert list(a["id"]) == list(b["id"])
    c = SkyModel(seed=8).stars_in_cone(120.0, 30.0, 0.8, mag_limit=15.0)
    assert not np.array_equal(a["ra"][:20], c["ra"][:20])


def test_planted_variable_and_comparison_stars(tmp_path):
    sky = SkyModel(seed=1)
    var, new = sky.plant(250.0, 40.0)
    assert new and var.planted and 10.0 <= var.mean_mag <= 13.0
    again, new2 = sky.plant(250.05, 40.02)
    assert again is var and not new2
    comps = sky.comparison_entries(250.0, 40.0, 1.0)
    assert comps and all(9.0 <= c["mag_v"] <= 14.5 for c in comps)
    assert all(math.hypot(c["ra_deg"] - 250.0, c["dec_deg"] - 40.0) > 30 / 3600 for c in comps)


# ── Geometry ──────────────────────────────────────────────────────────────────

def test_pixel_sky_round_trip_and_wcs_orientation():
    ra0, dec0, roll = 83.6, -5.4, 37.0
    cols = np.array([0.0, 539.5, 1079.0, 200.0])
    rows = np.array([0.0, 959.5, 1919.0, 1500.0])
    ra, dec = pixel_to_sky(cols, rows, ra0, dec0, roll, S50.scale_deg, S50.width, S50.height)
    c2, r2, front = sky_to_pixel(ra, dec, ra0, dec0, roll, S50.scale_deg, S50.width, S50.height)
    assert front.all()
    np.testing.assert_allclose(c2, cols, atol=1e-6)
    np.testing.assert_allclose(r2, rows, atol=1e-6)
    # Unrotated: north is up (row grows with Dec), east is left.
    _, r_n, _ = sky_to_pixel(ra0, dec0 + 0.1, ra0, dec0, 0.0, S50.scale_deg, S50.width, S50.height)
    c_e, _, _ = sky_to_pixel(ra0 + 0.1, dec0, ra0, dec0, 0.0, S50.scale_deg, S50.width, S50.height)
    assert r_n > 959.5 and c_e < 539.5
    w = frame_wcs_header(ra0, dec0, 0.0, S50.scale_deg, S50.width, S50.height)
    assert w["CD1_1"] < 0 < w["CD2_2"] and w["CRPIX1"] == 540.5


def test_render_draws_stars_where_the_catalogue_says():
    sky = SkyModel(seed=1)
    ra0, dec0 = 287.3, 43.1
    stars = sky.stars_in_cone(ra0, dec0, S50.half_diagonal_deg)
    img = render_frame(S50, [Pointing(ra0, dec0, 0.0)], stars,
                       Conditions(exposure_s=10, seed=1, hot_pixels=0))
    assert img.shape == (S50.height, S50.width)
    c, r, _ = sky_to_pixel(stars["ra"], stars["dec"], ra0, dec0, 0.0,
                           S50.scale_deg, S50.width, S50.height)
    inside = np.nonzero((c > 5) & (c < S50.width - 5) & (r > 5) & (r < S50.height - 5))[0]
    k = inside[0]                      # the brightest star in the frame
    assert stars["mag"][k] < 11
    x, y = int(round(c[k])), int(round(r[k]))
    assert img[y - 1:y + 2, x - 1:x + 2].max() > np.median(img) + 500
    dark = render_frame(S50, [Pointing(ra0, dec0, 0.0)], stars,
                        Conditions(exposure_s=10, seed=1, light=False))
    assert dark.max() < 25000 and solver.detect_stars(dark).shape[0] < 3


# ── Mount ─────────────────────────────────────────────────────────────────────

def _mount(**kw):
    t = [time.time()]
    m = MountModel(lat=31.5, lon=-99.2, clock=lambda: t[0], slew_rate_deg_s=10, **kw)
    m.connected = True
    m.unpark()
    return m, t


def test_goto_lands_on_target_and_tracks():
    m, t = _mount()
    ra = _overhead(-99.2)
    d = m.slew_to_radec(ra, 45.0)
    assert m.slewing
    t[0] += d + 2
    assert not m.slewing
    assert m.snapshot()["true_error_deg"] < 1e-6
    t[0] += 1800
    assert m.snapshot()["true_error_deg"] < 1e-6
    ra_h, dec = m.reported_radec()
    assert abs(ra_h - ra) < 1e-6 and abs(dec - 45.0) < 1e-6


def test_goto_from_tracking_takes_time_and_moves_through_the_sky():
    # A tracking mount follows its target, so the new goto has to start from
    # where the OLD target is. It used to start at its own end and finish at once.
    m, t = _mount()
    ra = _overhead(-99.2)
    t[0] += m.slew_to_radec(ra, 45.0) + 2
    assert not m.slewing and m.tracking
    start = m._axes_at(t[0])
    d = m.slew_to_radec((ra - 1.5) % 24.0, 25.0)
    assert d > 1.0
    assert m.slewing
    assert max(abs(a - b) for a, b in zip(m._axes_at(t[0]), start)) < 1e-6
    t[0] += d + 2
    assert not m.slewing
    assert m.snapshot()["true_error_deg"] < 1e-6
    ra_h, dec = m.reported_radec()
    assert abs(ra_h - (ra - 1.5) % 24.0) < 1e-6 and abs(dec - 25.0) < 1e-6


def test_wrong_clock_points_far_off_while_reporting_the_target():
    m, t = _mount()
    m.clock_offset_s = 2 * 3600
    ra = _overhead(-99.2, ahead_deg=-20)
    t[0] += m.slew_to_radec(ra, 40.0) + 2
    snap = m.snapshot()
    assert snap["true_error_deg"] > 15
    assert abs(snap["reported"]["ra_hours"] - ra) < 1e-4


def test_sync_corrects_a_misaligned_mount_nearby():
    m, t = _mount()
    m.axis_error = (1.5, 3.0)
    ra = _overhead(-99.2)
    t[0] += m.slew_to_radec(ra, 45.0) + 2
    off = m.snapshot()["true_error_deg"]
    assert off > 1.0
    true_ra, true_dec, _ = m.true_pointing()
    m.sync(true_ra / 15.0, true_dec)            # what a plate solve would say
    t[0] += m.slew_to_radec(ra, 45.0) + 2
    assert m.snapshot()["true_error_deg"] < off / 10


def _sep_arcsec(a, b):
    return skymath.angular_separation_deg(a[0], a[1], b[0], b[1]) * 3600


def test_goto_tracks_even_if_nobody_polls_slewing():
    """A client that waits out a blocking goto and starts exposing must get
    round stars: the mount tracks from arrival, not from the next poll."""
    m, t = _mount()
    ra = _overhead(-99.2)
    d = m.slew_to_radec(ra, 45.0)
    t[0] += d + 0.5                              # inside the settle time
    a = m.true_pointing()
    t[0] += 600
    b = m.true_pointing()
    assert _sep_arcsec(a, b) < 1
    assert _sep_arcsec(b, (ra * 15.0, 45.0)) < 1


def test_abort_slew_stops_where_the_mount_is():
    m, t = _mount()
    ra = _overhead(-99.2, ahead_deg=-40)
    d = m.slew_to_radec(ra, 10.0)
    t[0] += d / 2
    m.abort_slew()
    here = m.true_pointing()
    t[0] += 60
    later = m.true_pointing()
    assert not m.slewing
    assert _sep_arcsec(here, later) < 1          # holds the field it stopped on
    assert _sep_arcsec(later, (ra * 15.0, 10.0)) > 3600


def test_tracking_back_on_does_not_jump_to_an_old_target():
    m, t = _mount()
    t[0] += m.slew_to_radec(_overhead(-99.2), 45.0) + 2
    m.set_tracking(False)
    t[0] += 900                                  # the sky drifts 3.75 degrees
    before = m.true_pointing()
    m.set_tracking(True)
    after = m.true_pointing()
    t[0] += 300
    later = m.true_pointing()
    assert _sep_arcsec(before, after) < 1
    assert _sep_arcsec(after, later) < 1


def test_tracking_ignored_trails_at_the_sidereal_rate():
    m, t = _mount()
    m.tracking_ignored = True
    t[0] += m.slew_to_radec(_overhead(-99.2), 0.0) + 2
    a = m.true_pointing()
    t[0] += 10
    b = m.true_pointing()
    drift_arcsec = skymath.angular_separation_deg(a[0], a[1], b[0], b[1]) * 3600
    assert 120 < drift_arcsec < 180            # ~15"/s at the equator
    assert m.tracking


def test_commands_rejected_while_parked():
    t = [time.time()]
    m = MountModel(lat=31.5, lon=-99.2, clock=lambda: t[0])
    with pytest.raises(Exception) as exc:
        m.slew_to_radec(1.0, 10.0)
    assert getattr(exc.value, "number", None) == INVALID_WHILE_PARKED


# ── Solver double ─────────────────────────────────────────────────────────────

def _frame(tmp_path, ra0=287.3, dec0=43.1, roll=-61.0, light=True):
    sky = SkyModel(seed=1)
    stars = sky.stars_in_cone(ra0, dec0, S50.half_diagonal_deg + 0.05)
    img = render_frame(S50, [Pointing(ra0, dec0, roll)], stars,
                       Conditions(exposure_s=10, seed=3, light=light))
    path = tmp_path / "frame.fits"
    fits_lite.write_image(str(path), img, {"BAYERPAT": "CFA", "EXPTIME": 10.0})
    return path


def _astap(path, ra_deg, dec_deg, radius):
    fov = S50.height * S50.scale_deg
    return subprocess.run(
        [sys.executable, "-m", "sim.observatory.solver", "-f", str(path),
         "-ra", f"{ra_deg / 15:.6f}", "-spd", f"{90 + dec_deg:.4f}",
         "-r", str(radius), "-update", "-fov", f"{fov:.4f}"],
        capture_output=True, text=True, timeout=120)


def test_solver_writes_an_accurate_wcs(tmp_path):
    path = _frame(tmp_path)
    out = _astap(path, 287.3 + 0.3, 43.1 - 0.2, 0.52)
    assert out.returncode == 0, out.stdout + out.stderr
    _, h = fits_lite.read_image(str(path))
    assert h["PLTSOLVD"] is True
    ra, dec = pixel_to_sky(100, 200, h["CRVAL1"], h["CRVAL2"], h["CROTA2"],
                           S50.scale_deg, S50.width, S50.height)
    ra_t, dec_t = pixel_to_sky(100, 200, 287.3, 43.1, -61.0,
                               S50.scale_deg, S50.width, S50.height)
    assert skymath.angular_separation_deg(float(ra), float(dec),
                                          float(ra_t), float(dec_t)) * 3600 < 5


# Fields and camera rolls the solver double used to miss: the rotation vote
# took a 2-degree bin edge as the angle, which moves stars at the frame's edge
# far more than the translation vote tolerates. The pipeline then fell back to
# a pointing WCS with no roll and measured comparison stars on blank sky.
@pytest.mark.parametrize("ra0,dec0,roll", [
    (75.62, 3.5, -29.0), (86.87, 11.5, 25.0), (77.0, 21.5, 25.0),
    (87.67, 24.89, 52.7), (78.81, 10.27, -46.9), (81.41, 13.09, 67.1),
])
def test_solver_solves_any_roll(ra0, dec0, roll):
    sky = SkyModel(seed=1)
    stars = sky.stars_in_cone(ra0, dec0, S50.half_diagonal_deg + 0.05)
    img = render_frame(S50, [Pointing(ra0, dec0, roll)], stars,
                       Conditions(exposure_s=10, seed=0))
    sol = solver.solve(img, ra0, dec0, 3.0, S50.scale_deg, sky, bayer=True)
    assert sol["ok"], sol
    col, row, _ = sky_to_pixel(stars["ra"][:40], stars["dec"][:40], ra0, dec0, roll,
                               S50.scale_deg, S50.width, S50.height)
    got_c, got_r, _ = sky_to_pixel(stars["ra"][:40], stars["dec"][:40], sol["ra_deg"],
                                   sol["dec_deg"], sol["roll_deg"], S50.scale_deg,
                                   S50.width, S50.height)
    inside = (col > 0) & (col < S50.width) & (row > 0) & (row < S50.height)
    assert float(np.hypot(col - got_c, row - got_r)[inside].max()) < 1.0


def _cd_pixel_to_sky(h, col, row):
    """Pixel (0-based) to sky through the header's CD matrix, as astropy would."""
    from sim.observatory.render import deproject
    dx, dy = col + 1 - h["CRPIX1"], row + 1 - h["CRPIX2"]
    xi = h["CD1_1"] * dx + h["CD1_2"] * dy
    eta = h["CD2_1"] * dx + h["CD2_2"] * dy
    ra, dec = deproject(xi, eta, h["CRVAL1"], h["CRVAL2"])
    return float(ra), float(dec)


def _astap_fov(path, ra_deg, dec_deg, radius, fov):
    return subprocess.run(
        [sys.executable, "-m", "sim.observatory.solver", "-f", str(path),
         "-ra", f"{ra_deg / 15:.6f}", "-spd", f"{90 + dec_deg:.4f}",
         "-r", str(radius), "-update", "-fov", f"{fov:.4f}"],
        capture_output=True, text=True, timeout=120)


def test_solver_cd_matrix_matches_the_render(tmp_path):
    path = _frame(tmp_path)
    assert _astap(path, 287.3, 43.1, 0.52).returncode == 0
    _, h = fits_lite.read_image(str(path))
    for col, row in ((100, 200), (900, 1700), (540, 960)):
        got = _cd_pixel_to_sky(h, col, row)
        want = pixel_to_sky(col, row, 287.3, 43.1, -61.0,
                            S50.scale_deg, S50.width, S50.height)
        assert skymath.angular_separation_deg(*got, float(want[0]), float(want[1])) * 3600 < 5


def test_solver_solves_a_transposed_frame(tmp_path):
    """NodeAgent's centring path (alpaca/platesolve.solve_image_array)
    transposes the Alpaca image before it writes the FITS it solves, so the
    solver sees a mirrored field. Real ASTAP solves it; so must the double."""
    sky = SkyModel(seed=1)
    stars = sky.stars_in_cone(287.3, 43.1, S50.half_diagonal_deg + 0.05)
    img = render_frame(S50, [Pointing(287.3, 43.1, -61.0)], stars,
                       Conditions(exposure_s=10, seed=3, light=True))
    path = tmp_path / "transposed.fits"
    fits_lite.write_image(str(path), np.ascontiguousarray(img.T), {})
    rows = img.T.shape[0]
    out = _astap_fov(path, 287.3 + 0.2, 43.1 - 0.1, 0.52, rows * S50.scale_deg)
    assert out.returncode == 0, out.stdout + out.stderr
    _, h = fits_lite.read_image(str(path))
    assert h["CD1_1"] * h["CD2_2"] - h["CD1_2"] * h["CD2_1"] > 0   # flipped parity
    for col, row in ((100, 200), (900, 1700)):
        # Pixel (col, row) of the original is (row, col) of the transposed frame.
        got = _cd_pixel_to_sky(h, row, col)
        want = pixel_to_sky(col, row, 287.3, 43.1, -61.0,
                            S50.scale_deg, S50.width, S50.height)
        assert skymath.angular_separation_deg(*got, float(want[0]), float(want[1])) * 3600 < 5


def test_solver_respects_the_search_radius(tmp_path):
    path = _frame(tmp_path)
    # The field is 1.3 degrees from the hint: beyond a 0.8 degree search plus
    # half a field, so ASTAP would not report it, but inside a 2 degree one.
    out = _astap(path, 287.3, 43.1 + 1.3, 0.8)
    assert out.returncode == 1 and "No solution found!" in out.stdout
    assert _astap(path, 287.3, 43.1 + 1.3, 2.0).returncode == 0
    # A small radius still solves a frame centred on the hint.
    assert _astap(path, 287.3, 43.1, 0.3).returncode == 0


def test_solver_recovers_a_wide_hint_offset(tmp_path):
    path = _frame(tmp_path)
    out = _astap(path, 287.3, 43.1 + 8.5, 10.0)
    assert out.returncode == 0, out.stdout + out.stderr
    _, h = fits_lite.read_image(str(path))
    assert _sep_arcsec((h["CRVAL1"], h["CRVAL2"]), (287.3, 43.1)) < 5


def test_solver_fails_like_astap(tmp_path):
    path = _frame(tmp_path)
    far = _astap(path, 287.3 + 30, 43.1, 1.56)
    assert far.returncode == 1 and "No solution found!" in far.stdout
    blank = _frame(tmp_path, light=False)
    out = _astap(blank, 287.3, 43.1, 0.52)
    assert out.returncode == 1 and "Only" in out.stdout


# ── Alpaca server ─────────────────────────────────────────────────────────────

@pytest.fixture
def sim(tmp_path):
    lon = midnight_longitude()
    cfg = ObservatoryConfig(lon=lon, readout_s=0.2, slew_rate_deg_s=30,
                            comparison_file=str(tmp_path / "comps.json"))
    srv = ObservatoryServer(cfg, port=0).start()
    yield srv
    srv.stop()


class _Api:
    def __init__(self, base):
        self.base = base
        self.tx = 0

    def call(self, verb, dev, attr, **params):
        self.tx += 1
        params["ClientTransactionID"] = self.tx
        url = f"{self.base}/api/v1/{dev}/0/{attr}"
        if verb == "GET":
            r = requests.get(url, params=params, timeout=30)
        else:
            r = requests.put(url, data=params, timeout=30)
        r.raise_for_status()
        body = r.json()
        assert body["ClientTransactionID"] == self.tx
        return body

    def get(self, dev, attr, **p):
        body = self.call("GET", dev, attr, **p)
        assert body["ErrorNumber"] == 0, body
        return body["Value"]

    def put(self, dev, attr, **p):
        return self.call("PUT", dev, attr, **p)

    def control(self, what, payload=None):
        if payload is None:
            return requests.get(f"{self.base}/sim/v1/{what}", timeout=10).json()
        return requests.post(f"{self.base}/sim/v1/{what}", json=payload, timeout=10).json()


def _connect(api):
    assert api.put("telescope", "connected", Connected="true")["ErrorNumber"] == 0
    assert api.put("camera", "connected", Connected="true")["ErrorNumber"] == 0
    assert api.put("telescope", "unpark")["ErrorNumber"] == 0


def _wait(pred, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def test_discovery_answers_on_the_api_address(tmp_path):
    import json
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    udp_port = probe.getsockname()[1]
    probe.close()
    srv = ObservatoryServer(ObservatoryConfig(lon=midnight_longitude()), port=0,
                            discovery=True, discovery_port=udp_port).start()
    try:
        c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        c.settimeout(5)
        c.sendto(b"alpacadiscovery1", ("127.0.0.1", udp_port))
        reply, _ = c.recvfrom(1024)
        c.close()
        assert json.loads(reply) == {"AlpacaPort": srv.port}
        assert srv._udp.getsockname()[0] == "127.0.0.1"
    finally:
        srv.stop()


def test_discovery_hears_broadcasts_when_the_server_is_exposed():
    from sim.observatory.server import discovery_bind_address
    # Loopback stays on loopback, so nothing off this machine finds it.
    assert discovery_bind_address("127.0.0.1") == "127.0.0.1"
    assert discovery_bind_address("localhost") == "127.0.0.1"
    # An exposed server must hear NodeAgent's 255.255.255.255 broadcast,
    # which a socket bound to one LAN address never receives.
    assert discovery_bind_address("192.168.1.40") == ""
    assert discovery_bind_address("0.0.0.0") == ""


def test_management_identity_passes_the_node_seestar_check(sim):
    from alpaca.discovery import is_verified_seestar
    devs = requests.get(sim.base_url + "/management/v1/configureddevices",
                        timeout=30).json()["Value"]
    tel = [d for d in devs if d["DeviceType"] == "Telescope"][0]
    assert is_verified_seestar(tel["DeviceName"])
    assert tel["UniqueID"].startswith("SIM-")
    assert {d["DeviceType"] for d in devs} >= {"Telescope", "Camera", "FilterWheel", "Focuser"}


def test_slew_expose_download_and_truth(sim):
    api = _Api(sim.base_url)
    assert api.call("GET", "telescope", "rightascension")["ErrorNumber"] == NOT_CONNECTED
    _connect(api)
    ra = _overhead(sim.cfg.lon)
    assert api.put("telescope", "slewtocoordinatesasync",
                   RightAscension=ra, Declination=45.0)["ErrorNumber"] == 0
    assert _wait(lambda: not api.get("telescope", "slewing"))
    assert abs(api.get("telescope", "rightascension") - ra) < 1e-4
    api.put("camera", "startexposure", Duration=1.0, Light="true")
    assert api.get("camera", "camerastate") == 2
    assert _wait(lambda: api.get("camera", "imageready"))
    img = np.array(api.get("camera", "imagearray"))
    assert img.shape == (S50.height, S50.width)
    truth = api.control("state")
    assert truth["mount"]["true_error_deg"] < 1e-4
    assert truth["variables"] and truth["variables"][0]["planted"]
    frame = api.control("frame")
    assert frame["wcs"]["CTYPE1"] == "RA---TAN"


def test_seestar_park_and_capture_faults(sim):
    api = _Api(sim.base_url)
    _connect(api)
    api.control("faults", {"scenario": "seestar_stock",
                           "enable": {"capture_active": {"window_s": 30}}})
    body = api.put("telescope", "park")
    assert body["ErrorNumber"] == NOT_IMPLEMENTED
    assert "not implemented" in body["ErrorMessage"]
    api.put("camera", "startexposure", Duration=0.5, Light="true")
    assert _wait(lambda: api.get("camera", "imageready"))
    again = api.put("camera", "startexposure", Duration=0.5, Light="true")
    assert again["ErrorNumber"] == SEESTAR_CAPTURE_ACTIVE
    api.put("camera", "abortexposure")
    assert api.put("camera", "startexposure", Duration=0.5, Light="true")["ErrorNumber"] == 0


def test_camera_disconnected_and_sync_faults(sim):
    api = _Api(sim.base_url)
    api.control("faults", {"enable": {"camera_disconnected": {"failures": 2},
                                      "sync_invalid_operation": {}}})
    api.put("telescope", "connected", Connected="true")
    api.put("telescope", "unpark")
    errs = [api.put("camera", "connected", Connected="true")["ErrorNumber"] for _ in range(3)]
    assert errs == [NOT_CONNECTED, NOT_CONNECTED, 0]
    ra = _overhead(sim.cfg.lon)
    api.put("telescope", "slewtocoordinatesasync", RightAscension=ra, Declination=45.0)
    assert _wait(lambda: not api.get("telescope", "slewing"))
    body = api.put("telescope", "synctocoordinates", RightAscension=ra, Declination=45.0)
    assert body["ErrorNumber"] == INVALID_OPERATION
    api.control("faults", {"clear": True})
    assert api.put("telescope", "synctocoordinates",
                   RightAscension=ra, Declination=45.0)["ErrorNumber"] == 0


def test_imageready_race_and_truncated_frame(sim):
    api = _Api(sim.base_url)
    _connect(api)
    api.control("faults", {"enable": {"imageready_race": {"delay_s": 1.0},
                                      "truncated_image": {"rows": 590}}})
    api.put("camera", "startexposure", Duration=0.5, Light="true")
    assert _wait(lambda: api.get("camera", "imageready"))
    assert api.get("camera", "camerastate") == 2          # still "exposing"
    early = api.call("GET", "camera", "imagearray")
    if early["ErrorNumber"]:
        assert "no image" in early["ErrorMessage"]
    time.sleep(1.2)
    img = np.array(api.get("camera", "imagearray"))
    assert img.shape == (590, S50.width)


# ── The NodeAgent's own Alpaca client against the sim ────────────────────────

def test_node_alpaca_client_runs_a_frame(sim):
    from alpaca.camera import Camera
    from alpaca.telescope import Telescope

    host, port = "127.0.0.1", sim.port
    tel, cam = Telescope(host, port), Camera(host, port)
    tel.connect()
    cam.connect()
    tel.unpark()
    ra = _overhead(sim.cfg.lon)
    tel.slew_to_coordinates(ra, 45.0)
    assert abs(tel.ra() - ra) < 1e-3 and not tel.is_slewing()
    cam.expose(1.0, readout_timeout=20)
    img = np.asarray(cam.image_array())
    assert img.shape == (S50.height, S50.width)
    sim.obs.faults.enable("park_not_implemented")
    assert tel.park() == "tracking_stopped"      # the node's fallback (#203)
    assert not sim.obs.mount.tracking
