"""
Tests for the test campaign's safety envelope and park-on-failure
(sim/observatory/campaign.py). The end-to-end run against a simulated
Seestar lives in test_sim_rig.py's style at the bottom.
"""

import threading
import time
from datetime import datetime, timezone

import pytest

from sim import skymath
from sim.observatory import campaign as cmp
from sim.observatory.campaign import Campaign, Envelope

LAT, LON = 30.59, -98.12   # Starfront, Rockwood TX


def _env(**kw) -> Envelope:
    return Envelope(lat=LAT, lon=LON, **kw)


@pytest.mark.parametrize("alt,az", [(35, 10), (45, 100), (60, 200), (79, 350)])
def test_radec_inverts_altaz(alt, az):
    env = _env()
    when = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    ra_h, dec = env.radec(alt, az, when)
    got_alt, got_az = env.altaz(ra_h, dec, when)
    assert got_alt == pytest.approx(alt, abs=1e-6)
    assert (got_az - az + 180) % 360 - 180 == pytest.approx(0, abs=1e-6)


def test_altitude_floor_and_ceiling():
    env = _env(min_alt_deg=30, max_alt_deg=80)
    assert env.check_altaz(29.9, 180) and "floor" in env.check_altaz(29.9, 180)
    assert env.check_altaz(80.1, 180) and "ceiling" in env.check_altaz(80.1, 180)
    assert env.check_altaz(30, 180) is None
    assert env.check_altaz(float("nan"), 180)
    assert env.check_altaz(27, 180, margin=5) is None


def test_azimuth_window_wraps_through_north():
    env = _env(az_min_deg=300, az_max_deg=420)   # 300° → 60° through north
    assert env.check_altaz(45, 330) is None
    assert env.check_altaz(45, 10) is None
    assert env.check_altaz(45, 59) is None
    assert env.check_altaz(45, 180)
    assert env.check_altaz(45, 290)


def test_slew_cap_and_sun_limit():
    env = _env(max_slew_deg=20)
    a = env.radec(50, 180)
    b = env.radec(50, 240)
    assert env.check_slew(*b, current=a) and "cap" in env.check_slew(*b, current=a)
    assert env.check_slew(*b) is None
    day = _env(max_sun_alt_deg=-12)
    sun = skymath.sun_alt(LAT, LON, datetime.now(timezone.utc))
    assert (day.check_slew(*b) is not None) == (sun > -12)


@pytest.mark.parametrize("box", [dict(), dict(az_min_deg=90, az_max_deg=200),
                                 dict(min_alt_deg=40, max_alt_deg=60, max_slew_deg=15)])
def test_pointings_stay_inside_the_envelope(box):
    env = _env(**box)
    pts = env.pointings(6)
    assert len(pts) == 6
    prev = None
    for ra_h, dec in pts:
        assert env.check_altaz(*env.altaz(ra_h, dec)) is None
        if prev:
            assert env.check_slew(ra_h, dec, prev) is None
        prev = (ra_h, dec)


class _Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._body = code, body or {}
        self.content = b"x"
        self.text = str(self._body)
        self.ok = code < 400

    def json(self):
        return self._body


class FakeNode:
    """Enough of a NodeAgent for the campaign: a mount that slews to where it
    is told (or, with ``drift``, somewhere else) and parks."""

    def __init__(self, env, drift=None, slew_code=200):
        self.env = env
        alt_az = env.radec(-40, 0)
        self.tel = {"connected": True, "parked": True, "slewing": False,
                    "tracking": False, "busy": False, "ra": alt_az[0], "dec": alt_az[1]}
        self.drift, self.slew_code = drift, slew_code
        self.calls = []
        self.lock = threading.Lock()

    allowed_hosts = None
    server = {"address": "127.0.0.1", "port": 32323}

    def check_host(self):
        cmp.Node.check_host(self)

    def status(self, fresh=False):
        return {"connected": True, "server": dict(self.server),
                "telescope": dict(self.tel), "camera": {"supported": False},
                "focuser": {"supported": False}, "filterwheel": {"supported": False}}

    def telescope(self, fresh=False):
        return dict(self.tel)

    def get(self, path, **kw):
        self.calls.append(("GET", path))
        return _Resp(200, {"safe": True})

    def post(self, path, body=None, **kw):
        self.check_host()
        body = body or {}
        self.calls.append(("POST", path, body))
        if path == "/api/telescope/park":
            self.tel.update(parked=True, tracking=False)
            return _Resp(200, {"result": "parked"})
        if path == "/api/telescope/unpark":
            self.tel["parked"] = False
        if path == "/api/telescope/tracking":
            self.tel["tracking"] = bool(body.get("enabled"))
        if path == "/api/slew":
            if "ra" in body and isinstance(body["ra"], float):
                if self.env.altaz(body["ra"], body["dec"])[0] < 0:
                    return _Resp(403, {"error": "below the horizon"})
                if self.slew_code >= 400:
                    return _Resp(self.slew_code, {"error": "nope"})
                ra, dec = body["ra"], body["dec"]
                if self.drift:
                    ra, dec = self.drift
                self.tel.update(ra=ra, dec=dec)
                return _Resp(200)
            return _Resp(400, {"error": "refused"})
        if path == "/api/camera/expose":
            return _Resp(400, {"error": "too long"})
        return _Resp(200)

    def parks(self):
        return sum(1 for c in self.calls if c[1] == "/api/telescope/park")


def _campaign(node, env, **kw):
    kw.setdefault("pointings", 2)
    camp = Campaign(node, env, name="fake", kind="sim", **kw)
    camp.slew_start_s = 0.3
    return camp


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(cmp.time, "sleep", lambda s: None)


def test_a_clean_run_parks_once_at_the_end():
    env = _env()
    node = FakeNode(env)
    res = _campaign(node, env).run()
    assert res.ok, [s for s in res.steps if s.status != "pass"]
    assert res.parked_at_end and not res.emergency_parks
    assert node.parks() == 1


def test_a_failed_slew_parks_immediately():
    env = _env()
    node = FakeNode(env, slew_code=500)
    res = _campaign(node, env).run()
    assert not res.ok
    assert [s.name for s in res.failed] == ["slews"]
    assert res.emergency_parks[0]["reason"] == "step fail: slews"
    # The park went out before the next motion step ran.
    i_fail = next(i for i, c in enumerate(node.calls)
                  if c[1] == "/api/slew" and isinstance(c[2].get("ra"), float))
    assert node.calls[i_fail + 1][1] in ("/api/telescope/park",) or \
        any(c[1] == "/api/telescope/park" for c in node.calls[i_fail:i_fail + 4])


def test_a_mount_that_ends_up_elsewhere_fails_and_parks():
    env = _env()
    node = FakeNode(env, drift=env.radec(50, 90))
    res = _campaign(node, env).run()
    assert "slews" in [s.name for s in res.failed]
    assert "from the goto target" in res.failed[0].detail
    assert res.emergency_parks and res.parked_at_end


def test_a_run_stops_at_the_first_failure():
    env = _env()
    node = FakeNode(env, slew_code=500)
    res = _campaign(node, env).run()
    names = [s.name for s in res.steps]
    assert names[-1] == "slews" and "expose" not in names
    assert res.parked_at_end


def test_the_campaign_refuses_a_goto_outside_the_envelope():
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env)
    low = env.radec(10, 180)
    with pytest.raises(cmp.EnvelopeRefused):
        camp.slew(*low, "low")
    assert not any(c[1] == "/api/slew" for c in node.calls)


def test_watchdog_parks_a_mount_that_leaves_the_envelope():
    env = _env()
    node = FakeNode(env)
    node.tel.update(parked=False, tracking=True, ra=env.radec(50, 180)[0],
                    dec=env.radec(50, 180)[1])
    camp = _campaign(node, env)
    camp.armed.set()
    dog = cmp.Watchdog(camp, interval=0.01)
    dog.start()
    try:
        low = env.radec(5, 180)
        node.tel.update(ra=low[0], dec=low[1])
        deadline = time.monotonic() + 5
        while not node.parks() and time.monotonic() < deadline:
            dog.stop_event.wait(0.01)
    finally:
        dog.stop_event.set()
    assert node.parks() == 1
    assert "floor" in camp.result.envelope_breaches[0]["reason"]


def test_a_watchdog_park_mid_step_stops_the_run():
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env)
    orig = camp.s_tracking

    def tracking_then_breach():
        data = orig()
        camp.emergency_park("envelope breach: below the floor")
        return data

    camp.s_tracking = tracking_then_breach
    res = camp.run()
    assert [s.name for s in res.steps][-1] == "tracking on"
    assert not any(c[1] == "/api/slew" for c in node.calls)
    assert node.parks() == 1 and res.parked_at_end and not res.ok


def test_real_needs_confirmation_and_an_allowlist(capsys):
    assert cmp.main(["--real", "http://127.0.0.1:1"]) == 2
    assert "--confirm-real" in capsys.readouterr().err
    assert cmp.main(["--real", "http://127.0.0.1:1", "--confirm-real"]) == 2
    assert "--allow-host" in capsys.readouterr().err


def test_nothing_is_sent_while_the_node_is_on_someone_elses_scope():
    env = _env()
    node = FakeNode(env)
    node.allowed_hosts = {"172.22.6.32"}
    node.server = {"address": "172.22.5.55", "port": 32323}
    camp = _campaign(node, env, alpaca=("172.22.5.55", 32323))
    sent = []
    import requests
    orig_put = requests.put
    requests.put = lambda *a, **k: sent.append(a) or orig_put(*a, **k)
    try:
        res = camp.run()
    finally:
        requests.put = orig_put
    assert sent == []
    assert not any(c[0] == "POST" for c in node.calls)
    assert res.failed and "not an allowed host" in res.failed[0].detail
    assert "not an allowed host" in res.emergency_parks[0]["outcome"]


def test_switching_scopes_mid_run_stops_all_commands():
    env = _env()
    node = FakeNode(env)
    node.allowed_hosts = {"172.22.6.32"}
    node.server = {"address": "172.22.6.32", "port": 32323}
    orig = node.post

    def post(path, body=None, **kw):
        if path == "/api/telescope/tracking":
            node.server = {"address": "172.22.7.16", "port": 32323}
        return orig(path, body, **kw)

    node.post = post
    camp = _campaign(node, env, alpaca=("172.22.6.32", 32323))
    direct = []
    camp._park_via_alpaca = lambda entry: direct.append(camp.alpaca) or True
    res = camp.run()
    assert node.calls[-1][1] == "/api/telescope/unpark"
    assert res.failed[0].name == "tracking on"
    # The node no longer drives our scope, so it is parked over Alpaca directly.
    assert direct == [("172.22.6.32", 32323)]


def test_rearm_leaves_the_node_config_alone():
    # enable_auto_run makes the NodeAgent rewrite its config.yaml.
    env = _env()
    node = FakeNode(env)
    _campaign(node, env).run()
    rearm = [c for c in node.calls if c[1] == "/api/standdown/rearm"]
    assert rearm and all("enable_auto_run" not in c[2] for c in rearm)


def test_a_watchdog_park_between_pointings_stops_the_next_goto():
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env)
    orig = node.post

    def post(path, body=None, **kw):
        r = orig(path, body, **kw)
        if path == "/api/slew":
            camp.emergency_park("envelope breach: below the floor")
        return r

    node.post = post
    res = camp.run()
    assert sum(1 for c in node.calls if c[1] == "/api/slew") == 1
    assert not res.ok and res.parked_at_end


def test_tracking_waits_for_the_arm_to_finish_unfolding():
    # Starfront 2026-12-15: the S50 reported unparked while still slewing,
    # and the NodeAgent refused the tracking change with a 409.
    env = _env()
    node = FakeNode(env)
    orig_post, orig_tel = node.post, node.telescope
    unfolding = []

    def post(path, body=None, **kw):
        if path == "/api/telescope/unpark":
            unfolding.extend([1, 1, 1])
        if path == "/api/telescope/tracking" and unfolding:
            node.calls.append(("POST", path, body or {}))
            return _Resp(409, {"error": "Mount is slewing", "retryable": True})
        return orig_post(path, body, **kw)

    def telescope(fresh=False):
        tel = orig_tel(fresh)
        if unfolding:
            unfolding.pop()
            tel["slewing"] = True
        return tel

    node.post, node.telescope = post, telescope
    res = _campaign(node, env).run()
    assert res.ok, [(s.name, s.detail) for s in res.failed]


class FakeArm:
    """A Seestar's native control port: folds the arm on scope_park."""

    def __init__(self, closed=True, folds=True):
        self.is_closed, self.folds, self.parks = closed, folds, 0

    def closed(self):
        return self.is_closed

    def park(self):
        self.parks += 1
        self.is_closed = self.folds

    def unpark(self):
        self.is_closed = False


def _stock_seestar(node, park_code=500):
    """NodeAgent v1.0.190 on a stock S50: unpark opens the arm, park fails."""
    orig = node.post

    def post(path, body=None, **kw):
        if path == "/api/telescope/park":
            node.check_host()
            node.calls.append(("POST", path, body or {}))
            node.tel["tracking"] = False
            if park_code < 400:
                return _Resp(park_code, {"result": "tracking_stopped"})
            return _Resp(park_code, {"error": "1279 SET_SCOPE_SET_TRACK_STATE fail"})
        return orig(path, body, **kw)

    node.post = post


def _opening_arm(node, arm):
    orig = node.post

    def post(path, body=None, **kw):
        if path == "/api/telescope/unpark":
            arm.is_closed = False
        return orig(path, body, **kw)

    node.post = post


def test_native_park_folds_the_arm_when_the_node_park_fails():
    # Starfront 2026-12-15: the NodeAgent's park left the S50's arm open.
    env = _env()
    node = FakeNode(env)
    arm = FakeArm()
    _stock_seestar(node)
    _opening_arm(node, arm)
    res = _campaign(node, env, arm=arm).run()
    assert arm.parks == 1 and arm.is_closed
    assert res.parked_at_end is True
    assert res.failed[-1].name == "park"
    assert "arm closed by native scope_park" in res.failed[-1].detail


def test_native_park_after_an_emergency_park_that_only_stopped_tracking():
    env = _env()
    node = FakeNode(env, slew_code=500)
    arm = FakeArm()
    _stock_seestar(node, park_code=200)
    _opening_arm(node, arm)
    res = _campaign(node, env, arm=arm).run()
    assert res.failed[0].name == "slews"
    assert arm.parks == 1 and res.parked_at_end is True
    assert "native scope_park" in res.emergency_parks[0]["via"]


def test_a_clean_seestar_run_closes_the_arm_once():
    env = _env()
    node = FakeNode(env)
    arm = FakeArm()
    orig = node.post

    def post(path, body=None, **kw):
        if path == "/api/telescope/park":
            node.check_host()
            node.calls.append(("POST", path, body or {}))
            node.tel["tracking"] = False
            return _Resp(200, {"result": "tracking_stopped"})
        return orig(path, body, **kw)

    node.post = post
    _opening_arm(node, arm)
    res = _campaign(node, env, arm=arm).run()
    assert res.ok, [(s.name, s.detail) for s in res.failed]
    assert arm.parks == 1 and res.parked_at_end is True


def test_an_arm_that_stays_open_is_not_parked():
    env = _env()
    node = FakeNode(env)
    arm = FakeArm(folds=False)
    _stock_seestar(node)
    _opening_arm(node, arm)
    res = _campaign(node, env, arm=arm).run()
    assert not res.ok and res.parked_at_end is False
    assert "still open" in res.failed[-1].detail


def test_native_park_only_goes_to_an_allowed_host(monkeypatch):
    import alpaca.seestar_rpc as rpc
    touched = []
    monkeypatch.setattr(rpc, "SeestarRpcClient", lambda *a, **k: touched.append(a))
    monkeypatch.setattr(rpc, "SeestarNativeMount", lambda *a, **k: touched.append(a))
    arm = cmp.SeestarArm("172.22.5.55", {"172.22.6.32"})
    with pytest.raises(cmp.HostNotAllowed):
        arm.park()
    with pytest.raises(cmp.HostNotAllowed):
        arm.closed()
    assert touched == []


def test_a_natively_folded_arm_is_opened_before_tracking():
    # The NodeAgent reports unparked after a native fold, so its unpark is skipped.
    env = _env()
    node = FakeNode(env)
    node.tel["parked"] = False
    arm = FakeArm()
    _stock_seestar(node, park_code=200)
    res = _campaign(node, env, arm=arm).run()
    assert res.ok, [(s.name, s.detail) for s in res.failed]
    assert "native" in res.steps[2].detail
    assert arm.parks == 1 and res.parked_at_end is True


def test_the_watchdog_ignores_the_old_position_before_a_goto_starts():
    # Starfront 2026-12-15: the S50 reported Slewing=False at the horizon
    # for ~3 s after the goto, the watchdog read alt 2.5° and parked mid-goto.
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env)
    orig_post, orig_tel = node.post, node.telescope
    script, armed_before_motion = [], []

    def post(path, body=None, **kw):
        if path == "/api/slew" and isinstance((body or {}).get("ra"), float):
            old = dict(node.tel)
            r = orig_post(path, body, **kw)
            script.extend([("idle", old), ("idle", old), ("moving", old), ("moving", old)])
            return r
        return orig_post(path, body, **kw)

    def telescope(fresh=False):
        if script:
            kind, old = script.pop(0)
            if kind == "idle":
                armed_before_motion.append(camp.armed.is_set() and not node.calls[-1][1] == "/api/slew")
            return {**old, "slewing": kind == "moving"}
        return orig_tel(fresh)

    node.post, node.telescope = post, telescope
    res = camp.run()
    assert res.ok, [(s.name, s.detail) for s in res.failed]
    assert not res.emergency_parks
    assert armed_before_motion and not armed_before_motion[0]


def test_a_node_that_stops_answering_mid_goto_is_parked(monkeypatch):
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env)
    clock = [1000.0]
    monkeypatch.setattr(cmp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cmp.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    orig_post, orig_tel = node.post, node.telescope
    down = []

    def post(path, body=None, **kw):
        if path == "/api/slew" and isinstance((body or {}).get("ra"), float):
            down.append(1)
            return _Resp(200)
        return orig_post(path, body, **kw)

    def telescope(fresh=False):
        if down:
            raise ConnectionError("node gone")
        return orig_tel(fresh)

    node.post, node.telescope = post, telescope
    camp._park_via_node = lambda entry: True
    res = camp.run()
    assert "stopped answering" in res.failed[0].detail
    assert res.emergency_parks


def test_a_slow_seestar_exposure_is_waited_for(monkeypatch):
    """Starfront 2026-12-15: a 5 s frame took 110 s to reach image-ready."""
    env = _env()
    node = FakeNode(env)
    camp = _campaign(node, env, frame_check=False)
    camp.caps["camera"] = True
    clock = [1000.0]
    monkeypatch.setattr(cmp.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cmp.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    started = []

    def post(path, body=None, **kw):
        started.append(clock[0])
        return _Resp(200, {"request_id": "r1"})

    def status(fresh=False):
        done = clock[0] - started[0] >= 110
        le = {"request_id": "r1", "done": done, "phase": "done" if done else "exposing",
              "fits_written": ["fits_export/a.fits"] if done else []}
        return {"camera": {"last_exposure": le}}

    node.post, node.status = post, status
    data = camp.s_expose()
    assert data["fits"] == "fits_export/a.fits"
    assert data["elapsed_s"] >= 110
