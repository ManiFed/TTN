"""
The faults real Seestar nights have hit, replayed through a real NodeAgent.

Each test starts a simulated Seestar with one fault (or a night's scenario)
turned on, drives the NodeAgent through the step that fault broke on the
night, and checks the node either recovers or says plainly what went wrong.
The issue numbers are where each fault was first seen.

Skipped where the NodeAgent's own packages (flask, astropy, photutils) are
not installed; CI installs them.
"""

import os
import time

import pytest
import requests

from sim import skymath
from sim.observatory import rig as rig_mod
from tests.test_sim_rig import (_alpaca, _args, _high_in_the_south, _needs_node_stack,
                                _start_node_session, _wait)

pytest.importorskip("yaml")


@pytest.fixture
def night(tmp_path):
    """Start one rig with the faults given as ``--fault``/``--scenario`` args,
    connect its NodeAgent and unpark. Yields the session namespace."""
    _needs_node_stack()
    rigs = []

    def start(*fault_args, unpark=True, camera_wait_s=30):
        args = _args(tmp_path, "--log-level", "INFO", *fault_args)
        rig = rig_mod.Rig(args).start()
        rigs.append(rig)
        return _start_node_session(rig, camera_wait_s=camera_wait_s) if unpark else rig

    yield start
    for rig in rigs:
        rig.stop()


def _truth(s):
    return requests.get(s.sim + "/sim/v1/state", timeout=10).json()


def _faults(s, body):
    r = requests.post(s.sim + "/sim/v1/faults", json=body, timeout=10)
    assert r.status_code < 400, r.text


def _expose(s, seconds=5, target_name="SIM FAULT TEST"):
    """Expose through the node; return its last_exposure record when done."""
    r = requests.post(s.node + "/api/camera/expose",
                      json={"seconds": seconds, "target_name": target_name}, timeout=60)
    assert r.status_code < 400, r.text + "\n" + s.log()
    req_id = r.json().get("request_id")

    def done():
        last = (s.status().get("camera") or {}).get("last_exposure") or {}
        return last if last.get("request_id") == req_id and last.get("done") else None

    assert _wait(done, 120), s.log(80)
    return done()


def _center(s, ra_h, dec, **extra):
    r = requests.post(s.node + "/api/center/run",
                      json={"ra": ra_h, "dec": dec, "force": True, **extra}, timeout=30)
    assert r.status_code < 400, r.text + "\n" + s.log()

    # The run starts on a background thread, so a status read can come
    # before it does. Every run ends with a result or an error set, and each
    # test's node runs centering once, so wait for that, not just running=False.
    def finished():
        st = requests.get(s.node + "/api/center/status", timeout=10).json()
        done = not st.get("running") and (st.get("result") is not None
                                           or st.get("error") is not None)
        return st if done else None

    assert _wait(finished, 600), s.log(120)
    return finished()


# ── Pointing ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fault", [
    # The 2026-10-05 night's faults: a misaligned alt-az mount and
    # SyncToCoordinates refused (#148), so centering corrects by offset. The
    # night's own ~16° miss is out of the simulated solver's 10° search (real
    # ASTAP's wide fallback reaches it, slowly), so this replays a ~9° miss.
    ("--fault", "pointing_offset:alt_deg=5,az_deg=15",
     "--fault", "sync_invalid_operation"),
    # A mount clock 2 h wrong puts every goto 30° off in hour angle.
    ("--fault", "clock_offset"),
])
def test_centering_recovers_a_large_pointing_error(night, fault):
    s = night(*fault)
    ra_h, dec = _high_in_the_south(s.inst.sim.cfg.lat, s.inst.sim.cfg.lon, alt=60.0)
    result = _center(s, ra_h, dec, tolerance_arcmin=3.0, max_iterations=6)
    mount = _truth(s)["mount"]
    target = (ra_h * 15.0, dec)
    off = skymath.angular_separation_deg(mount["true"]["ra_deg"], mount["true"]["dec_deg"],
                                         *target)
    assert off * 60 < 5.0, (
        f"still {off:.2f}° off after centering: {result}\n{s.log(120)}")


def test_centering_says_why_when_every_solve_fails(night):
    """ASTAP finding nothing must end centering with a reason, not hang."""
    s = night("--fault", "solver_no_solution")
    ra_h, dec = _high_in_the_south(s.inst.sim.cfg.lat, s.inst.sim.cfg.lon, alt=60.0)
    result = _center(s, ra_h, dec, max_iterations=2)
    assert result.get("error") or not (result.get("result") or {}).get("success", True), result
    text = str(result).lower()
    assert "solve" in text or "solution" in text, result


# ── Park and stand-down ───────────────────────────────────────────────────────

def test_park_without_driver_park_stops_tracking(night):
    """The Seestar's driver has no Park (error 1024, #203). The node stops
    tracking instead and says so, rather than reporting a park or failing."""
    s = night("--scenario", "seestar_stock")
    r = requests.post(s.node + "/api/telescope/tracking", json={"enabled": True}, timeout=30)
    assert r.status_code < 400, r.text
    assert _wait(lambda: _alpaca(s.sim, "GET", "telescope", "tracking"), 30), s.log()
    r = requests.post(s.node + "/api/telescope/park", json={}, timeout=60)
    body = r.json()
    assert r.status_code < 400, body
    assert body.get("result") in ("tracking_stopped", "pending"), body
    assert _wait(lambda: not _alpaca(s.sim, "GET", "telescope", "tracking"), 30), s.log()


def test_stand_down_leaves_the_mount_still(night):
    """After a stand-down nothing moves the mount or starts an exposure (#135),
    even while a parked Seestar reports a fixed 1.03h +61° position."""
    s = night("--scenario", "seestar_stock")
    # Start tracking first, so the check below shows the stand-down stopped it.
    r = requests.post(s.node + "/api/telescope/tracking", json={"enabled": True}, timeout=30)
    assert r.status_code < 400, r.text
    assert _wait(lambda: _alpaca(s.sim, "GET", "telescope", "tracking"), 30), s.log()
    r = requests.post(s.node + "/api/standdown",
                      json={"reason": "sim fault test", "disable_auto_run": False}, timeout=30)
    assert r.status_code < 400, r.text
    assert _wait(lambda: not _alpaca(s.sim, "GET", "telescope", "tracking"), 30), s.log()
    before = _truth(s)
    time.sleep(20)
    after = _truth(s)
    moved = skymath.angular_separation_deg(
        before["mount"]["true"]["ra_deg"], before["mount"]["true"]["dec_deg"],
        after["mount"]["true"]["ra_deg"], after["mount"]["true"]["dec_deg"])
    # Untracked, the sky drifts 15"/s past a still mount: 20 s is 0.08°.
    assert moved < 0.2, f"mount moved {moved:.2f}° after stand-down\n{s.log(80)}"
    assert after["camera"]["frames"] == before["camera"]["frames"], after["camera"]
    # A target well above the horizon, so only the stand-down can refuse it.
    ra_h, dec = _high_in_the_south(s.inst.sim.cfg.lat, s.inst.sim.cfg.lon)
    r = requests.post(s.node + "/api/slew", json={"ra": ra_h, "dec": dec}, timeout=30)
    assert r.status_code >= 400, "a slew was accepted while stood down"
    assert r.json().get("stood_down") is True, r.text


# ── Camera ────────────────────────────────────────────────────────────────────

def test_back_to_back_exposures_survive_the_capture_faults(night):
    """The 2026-09-16 night: 1279 'capture is active', ImageReady before the
    image exists, and a jump to a stale position after readout (#131, #133)."""
    s = night("--scenario", "starfront_2026_09_16")
    ra_h, dec = _high_in_the_south(s.inst.sim.cfg.lat, s.inst.sim.cfg.lon)
    r = requests.post(s.node + "/api/slew", json={"ra": ra_h, "dec": dec}, timeout=120)
    assert r.status_code < 400, r.text
    assert _wait(lambda: not _alpaca(s.sim, "GET", "telescope", "slewing"), 60)
    from astropy.io import fits

    full = {int(_alpaca(s.sim, "GET", "camera", "cameraxsize")),
            int(_alpaca(s.sim, "GET", "camera", "cameraysize"))}
    for i in range(2):
        last = _expose(s, seconds=5)
        assert not last.get("error") and last.get("fits_written"), (i, last, s.log(80))
        path = last["fits_written"][0]
        local = path if os.path.isabs(path) else str(s.inst.workdir / path)
        shape = fits.getdata(local).shape
        # A truncated readout still makes a big file, so check the frame size.
        assert set(shape[-2:]) == full, (i, path, shape, full)
        # The jump after the first readout leaves the mount about 27° away, on
        # the stale 20.22h +38.4 field, so a second frame taken without a
        # reslew lands there. 2° allows for the scenario's goto error.
        frame = requests.get(s.sim + "/sim/v1/frame", timeout=10).json()
        centre = frame["true_center"]
        off = skymath.angular_separation_deg(centre["ra_deg"], centre["dec_deg"],
                                             ra_h * 15.0, dec)
        assert off < 2.0, (f"frame {i} was taken {off:.1f}° from the target", s.log(80))


def test_camera_that_starts_disconnected_is_reconnected(night):
    """The camera can fail its first connects (1031) while the mount is fine
    (#210); the supervisor keeps retrying and the node can expose."""
    # Three failed connects: the node's own, then the supervisor's retries
    # 30 s and 60 s apart, so the camera is back about 90 s in.
    s = night("--fault", "camera_disconnected:failures=3", camera_wait_s=180)
    last = _expose(s, seconds=2)
    assert not last.get("error") and last.get("fits_written"), (last, s.log(80))


def test_a_network_drop_mid_night_is_survived(night):
    """Wi-Fi drops for 20 s (#131): the node comes back without a restart."""
    s = night()
    _faults(s, {"enable": {"network_drop": {"seconds": 20}}})
    time.sleep(25)
    assert _wait(lambda: (s.status().get("camera") or {}).get("connected")
                 and (s.status().get("telescope") or {}).get("connected"), 90), s.log(80)
    last = _expose(s, seconds=2)
    assert not last.get("error") and last.get("fits_written"), (last, s.log(80))


# ── Photometry ────────────────────────────────────────────────────────────────

def test_blank_frames_are_reported_as_no_light(night):
    """Arm closed or cover on (#202): photometry says no light reached the
    sensor instead of a plate-solve or zero-point error."""
    s = night("--fault", "no_light")
    last = _expose(s, seconds=5)
    assert last.get("fits_written"), (last, s.log(80))
    path = last["fits_written"][0]
    r = requests.post(s.node + "/api/photometry/enqueue",
                      json={"path": path, "target_name": "SIM FAULT TEST"}, timeout=30)
    assert r.status_code < 400, r.text

    def rejection():
        rej = (s.status().get("photometry") or {}).get("last_rejection") or {}
        return rej if rej.get("fits_file") == os.path.basename(path) else None

    assert _wait(rejection, 300), s.log(80)
    assert rejection()["reason_code"] == "no_light_reaching_sensor", rejection()
