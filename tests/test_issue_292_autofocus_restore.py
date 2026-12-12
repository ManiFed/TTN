"""Issue #292: autofocus on Seestar Bayer frames, and cancel/restore.

Starfront 2026-12-11: node_autofocus read the 4.0 px fallback at every sweep
position on raw Seestar mosaic frames, and cancelling the run left the
focuser at an unknown sweep position with no MCP tool to put it back.
"""
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from alpaca.autofocus import (AutofocusCancelled, AutofocusError,
                              autofocus_device, focus_frame, run_autofocus)
from alpaca.camera import ExposureCancelled
from src.photometry import _estimate_fwhm

BEST = 1580
H, W = 300, 300
STARS = [(40 + 55 * (i % 4), 40 + 55 * (i // 4)) for i in range(16)]
# Seestar-like colour response on an RGGB mosaic: red and blue sites see far
# less of a star than green ones, so a raw star is a checkerboard.
GAIN = np.tile(np.array([[0.45, 1.0], [1.0, 0.3]]), (H // 2, W // 2))


def _hot_pixels(img, n=80, seed=7):
    rng = np.random.default_rng(seed)
    ys = rng.integers(5, H - 5, n)
    xs = rng.integers(5, W - 5, n)
    img[ys, xs] += 3000.0
    return img


def _mosaic(fwhm_px, n_stars, seed=0):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:H, 0:W]
    sigma = fwhm_px / 2.355
    light = np.zeros((H, W))
    for (y, x) in STARS[:n_stars]:
        light += 3000.0 * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma ** 2))
    img = 500.0 + light * GAIN + rng.normal(0.0, 8.0, size=(H, W))
    return _hot_pixels(img)


class FakeFocuser:
    def __init__(self, pos):
        self.pos = pos
        self.moves = []

    def position(self):
        return self.pos

    def move(self, p):
        self.moves.append(p)
        self.pos = p


class SeestarCamera:
    """Raw-mosaic camera (ALPACA SensorType 2) with hot pixels."""

    def __init__(self, focuser):
        self.focuser = focuser
        self.timeouts = []
        self._c = MagicMock()
        self._c._get.side_effect = lambda prop: {"sensortype": 2,
                                                 "maxadu": 65535}.get(prop)

    def expose(self, *_a, **_k):
        pass

    def image_array(self, timeout=None):
        self.timeouts.append(timeout)
        d = abs(self.focuser.pos - BEST)
        return _mosaic(3.0 + d / 100 * 2.0, 16).T


def test_raw_mosaic_loses_defocused_stars():
    # The checkerboard fails DAOStarFinder's shape filters, so a raw mosaic
    # with slightly defocused stars reads as "no stars" -- which, with the
    # old 4.0 px fallback, was every sweep position on the Seestar (#292).
    raw = _mosaic(5.0, 16)
    assert np.isnan(_estimate_fwhm(raw, fallback_px=float("nan"), min_sources=3))
    prepared = focus_frame(raw, bayer=True, full_scale=65535)
    fwhm = _estimate_fwhm(prepared, fallback_px=float("nan"), min_sources=3)
    assert fwhm == pytest.approx(5.0, abs=0.5)


def test_hot_pixels_alone_are_not_a_focus_measurement():
    prepared = focus_frame(_mosaic(3.0, 0), bayer=True, full_scale=65535)
    assert np.isnan(_estimate_fwhm(prepared, fallback_px=float("nan"),
                                   min_sources=3))


def test_prepared_mosaic_measures_real_stars():
    sharp = focus_frame(_mosaic(3.0, 16), bayer=True, full_scale=65535)
    soft = focus_frame(_mosaic(7.0, 16), bayer=True, full_scale=65535)
    f_sharp = _estimate_fwhm(sharp, fallback_px=float("nan"), min_sources=3)
    f_soft = _estimate_fwhm(soft, fallback_px=float("nan"), min_sources=3)
    assert np.isfinite(f_sharp) and np.isfinite(f_soft)
    assert f_sharp < f_soft


def test_sweep_on_seestar_mosaic_finds_focus():
    foc = FakeFocuser(1500)
    cam = SeestarCamera(foc)
    res = autofocus_device(foc, cam, settle_s=0, step_size=50, steps_per_side=4,
                           readout_timeout=45.0)
    assert all(s.fwhm is not None for s in res.samples)
    assert abs(res.best_position - BEST) <= 50
    assert foc.pos == res.best_position
    # The download is bounded by the readout budget, not the 300 s default.
    assert cam.timeouts and all(t == 45.0 for t in cam.timeouts)


def test_cancel_during_exposure_restores_start_position():
    foc = FakeFocuser(1500)
    cam = SeestarCamera(foc)
    calls = {"n": 0}

    def expose(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 5:  # sample 5 — where the Starfront run sat
            raise ExposureCancelled("Exposure cancelled")

    cam.expose = expose
    with pytest.raises(AutofocusCancelled) as info:
        autofocus_device(foc, cam, settle_s=0, step_size=50, steps_per_side=5)
    assert foc.pos == 1500
    assert info.value.restored is True
    assert info.value.start_position == 1500
    assert "returned to start position 1500" in str(info.value)


def test_cancel_between_steps_reports_restore():
    moves = []
    flag = {"cancel": False}

    def move(p):
        moves.append(p)

    def measure():
        if len(moves) == 3:
            flag["cancel"] = True
        return 3.0

    with pytest.raises(AutofocusCancelled) as info:
        run_autofocus(move, measure, start_position=1000, step_size=10,
                      steps_per_side=3, settle_s=0,
                      cancel_check=lambda: flag["cancel"],
                      position_fn=lambda: moves[-1])
    assert moves[-1] == 1000
    assert info.value.restored is True


def test_cancel_with_failed_restore_says_so():
    state = {"cancel": False}

    def move(p):
        if p == 1000 and state["cancel"]:
            raise RuntimeError("focuser refused move")

    def measure():
        state["cancel"] = True
        return 3.0

    with pytest.raises(AutofocusCancelled) as info:
        run_autofocus(move, measure, start_position=1000, step_size=10,
                      steps_per_side=2, settle_s=0,
                      cancel_check=lambda: state["cancel"])
    assert info.value.restored is False
    assert "focuser refused move" in info.value.restore_error
    assert "could not confirm" in str(info.value)


def test_mid_sweep_failure_restores_start_position():
    foc = FakeFocuser(1500)
    cam = SeestarCamera(foc)
    calls = {"n": 0}

    def expose(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 5:
            raise TimeoutError("Camera exposure did not complete")

    cam.expose = expose
    with pytest.raises(AutofocusError) as info:
        autofocus_device(foc, cam, settle_s=0, step_size=50, steps_per_side=5)
    assert foc.pos == 1500
    assert info.value.restored is True
    assert "sample 5/11" in str(info.value)


def test_mono_frames_are_not_binned():
    img = _mosaic(3.0, 16)
    out = focus_frame(img, bayer=False)
    assert out.shape == img.shape
    # Hot pixels are removed but stars keep their peaks.
    y, x = STARS[0]
    assert out[y, x] == pytest.approx(img[y, x])


# ── Dashboard endpoints and MCP tools ─────────────────────────────────────

from src import dashboard as dash  # noqa: E402


@pytest.fixture
def client():
    foc = FakeFocuser(1234)
    foc.is_moving = lambda: False
    state = dict(dash._focus_state)
    state.update({"running": False, "start_position": 1500,
                  "focuser_restored": False})
    with patch.object(dash, "_foc", foc), \
            patch.object(dash, "_focus_state", state), \
            patch.object(dash, "_sched_state", {"running": False}), \
            patch.object(dash, "_preview_commands_allowed", lambda: True), \
            patch.object(dash, "_load_config", lambda: {}):
        c = dash.app.test_client()
        c.foc = foc
        c.state = state
        yield c


def test_focus_position_endpoint(client):
    body = client.get("/api/focus/position").get_json()
    assert body["position"] == 1234
    assert body["autofocus_start_position"] == 1500


def test_focus_move_restore(client):
    r = client.post("/api/focus/move", json={"restore": True})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["position"] == 1500
    assert client.foc.pos == 1500
    assert client.state["focuser_restored"] is True


def test_focus_move_refused_during_autofocus(client):
    client.state["running"] = True
    r = client.post("/api/focus/move", json={"position": 1400})
    assert r.status_code == 409
    assert client.foc.pos == 1234


def test_focus_move_needs_a_position(client):
    r = client.post("/api/focus/move", json={})
    assert r.status_code == 400


def test_mcp_focuser_tools():
    from telescope_mcp.client import AgentClient
    from telescope_mcp.local_server import build_server
    from tests.test_mcp_guards import call

    agent = MagicMock(spec=AgentClient)
    agent.get.return_value = {"position": 1500}
    agent.post.return_value = {"ok": True}
    server = build_server(agent, with_cloud=False)
    with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "sim"}, clear=True):
        ok, _ = call(server, "node_focuser_status", {})
        assert ok
        agent.get.assert_called_with("/api/focus/position")
        ok, _ = call(server, "node_focuser_move", {"restore": True})
        assert ok
        assert agent.post.call_args[0][:2] == ("/api/focus/move", {"restore": True})


def test_focus_move_rechecks_guards_under_device_lock(client):
    calls = {"n": 0}

    def allowed():
        calls["n"] += 1
        return calls["n"] == 1  # capture starts while the move waits

    with patch.object(dash, "_preview_commands_allowed", allowed):
        r = client.post("/api/focus/move", json={"position": 1400})
    assert r.status_code == 409
    assert client.foc.pos == 1234


def test_reconnect_forgets_restore_target(client):
    dash._forget_focus_restore_target()
    assert client.state["start_position"] is None
    r = client.post("/api/focus/move", json={"restore": True})
    assert r.status_code == 400
