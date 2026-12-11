"""A manual expose after centering must guard the centered target.

Found on a simulated night (2026-12-11): after node_center_start moved the
mount to a new target, node_expose still guarded the earlier /api/slew
position, decided the mount had "left target", aborted and reslewed back to
the old field. The frames carried the new target's name but showed the old
field, and their photometry went into AAVSO files under the wrong star.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import src.dashboard as dash


def _fake_result():
    return SimpleNamespace(success=True, error_arcmin=0.01,
                           as_dict=lambda: {"success": True})


class _Mount:
    def __init__(self, fail_on_slew=None):
        self.slews = []
        self.syncs = []
        self.fail_on_slew = fail_on_slew

    def slew_to_coordinates(self, ra_h, dec):
        self.slews.append((ra_h, dec))
        if self.fail_on_slew == len(self.slews):
            raise RuntimeError("completion read failed after the goto")

    def sync_to_coordinates(self, ra_h, dec):
        self.syncs.append((ra_h, dec))


def _centering(gotos, *, raises=None):
    """A centering run that issues ``gotos`` (mount coords) and then ends.

    A ``("sync", ra_h, dec)`` entry syncs the mount instead of slewing it.
    """
    def fake(telescope, camera, *a, **k):
        for step in gotos:
            if step[0] == "sync":
                telescope.sync_to_coordinates(step[1], step[2])
            else:
                telescope.slew_to_coordinates(*step)
        if raises is not None:
            raise raises
        return _fake_result()
    return fake


def _run(fake, mount=None):
    with patch.object(dash, "_tel", mount or _Mount()), \
            patch("alpaca.platesolve.center_on_target_device", side_effect=fake):
        dash._center_run_body(109.32363, -3.5, exposure_s=2.0,
                              tolerance_arcmin=2.0, max_iterations=3,
                              settle_s=0.0)


def test_centering_replaces_the_old_commanded_slew():
    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")  # old field
    _run(_centering([(109.32363 / 15.0, -3.5)]))
    ra_h, dec = dash._commanded_slew_radec()
    assert abs(ra_h - 109.32363 / 15.0) < 1e-9
    assert dec == -3.5
    assert dash._state["last_commanded_slew"]["label"] == "center"


def test_guard_keeps_the_offset_corrected_mount_position():
    """With an optical offset, centering parks the mount away from the sky
    target on purpose; the guard must keep that, not the sky target."""
    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")
    sky = (109.32363 / 15.0, -3.5)
    corrected = (sky[0], -5.5)  # mount commanded 2 deg south to land on target
    _run(_centering([sky, corrected]))
    assert dash._commanded_slew_radec() == corrected


def test_sync_with_no_later_goto_falls_back_to_the_live_position():
    """A sync moves the mount's frame; the goto before it is stale."""
    _run(_centering([(8.0, 0.0), ("sync", 8.0, 10.0)]))
    assert dash._state["last_commanded_slew"] is None


def test_goto_after_a_sync_is_recorded():
    _run(_centering([(8.0, 0.0), ("sync", 8.0, 10.0), (8.0, 0.0)]))
    assert dash._commanded_slew_radec() == (8.0, 0.0)


def test_goto_that_fails_after_moving_drops_the_stale_record():
    """A correction goto can move the mount and then fail its final read."""
    from alpaca.platesolve import CenteringError

    def fake(telescope, camera, *a, **k):
        telescope.slew_to_coordinates(8.0, 0.0)
        try:
            telescope.slew_to_coordinates(8.0, -2.0)
        except RuntimeError:
            raise CenteringError("lost the mount")
        return _fake_result()

    _run(fake, mount=_Mount(fail_on_slew=2))
    assert dash._state["last_commanded_slew"] is None


def test_failed_centering_still_points_the_guard_at_its_last_goto():
    from alpaca.platesolve import CenteringError

    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")
    _run(_centering([(49.64366 / 15.0, -8.5)],
                    raises=CenteringError("No solution found!")))
    ra_h, dec = dash._commanded_slew_radec()
    assert abs(ra_h - 49.64366 / 15.0) < 1e-9 and dec == -8.5


def test_move_axis_forgets_the_old_target():
    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")
    fake_tel = SimpleNamespace(move_axis=lambda axis, rate: None)
    with patch.object(dash, "_tel", fake_tel), \
            patch.object(dash, "_science_capture_active", return_value=False):
        client = dash.app.test_client()
        r = client.post("/api/telescope/moveaxis",
                        json={"ra_rate": 0.5, "dec_rate": 0})
    assert r.status_code == 200, r.get_json()
    assert dash._commanded_slew_radec() == (None, None)


def test_move_axis_forgets_the_old_target_even_if_one_axis_fails():
    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")

    def move_axis(axis, rate):
        if axis == 1:
            raise RuntimeError("Dec axis refused")

    fake_tel = SimpleNamespace(move_axis=move_axis)
    with patch.object(dash, "_tel", fake_tel), \
            patch.object(dash, "_science_capture_active", return_value=False):
        client = dash.app.test_client()
        r = client.post("/api/telescope/moveaxis",
                        json={"ra_rate": 0.5, "dec_rate": 0.5})
    assert r.status_code == 500
    assert dash._commanded_slew_radec() == (None, None)


def test_offset_centering_keeps_the_sky_target_for_fits_and_photometry():
    sky = (109.32363 / 15.0, -3.5)
    _run(_centering([sky, (sky[0], -5.5)]))
    assert dash._commanded_slew_radec() == (sky[0], -5.5)   # guard: mount
    ra_h, dec = dash._commanded_sky_radec()                  # headers: sky
    assert abs(ra_h - sky[0]) < 1e-9 and dec == -3.5


def test_expose_is_refused_while_centering_runs():
    with dash._center_lock:
        dash._center_state["running"] = True
    try:
        with patch.object(dash, "_cam", SimpleNamespace()):
            r = dash.app.test_client().post("/api/camera/expose",
                                            json={"duration": 2})
    finally:
        with dash._center_lock:
            dash._center_state["running"] = False
    assert r.status_code == 409


def _altaz_slew(fake_tel):
    with patch.object(dash, "_tel", fake_tel), \
            patch.object(dash, "_safety_mgr", None), \
            patch.object(dash, "_science_capture_active", return_value=False), \
            patch.object(dash, "_stand_down_latched", return_value=False), \
            patch.object(dash, "_check_mount_idle_for_slew"), \
            patch.object(dash, "_sync_mount_site_time"), \
            patch.object(dash, "_mark_slew_started"):
        return dash.app.test_client().post(
            "/api/slew", json={"mode": "altaz", "alt": 45, "az": 120})


def test_altaz_slew_forgets_the_old_target():
    dash._remember_commanded_slew(5.2516, 11.5, label="center")
    r = _altaz_slew(SimpleNamespace(begin_slew_altaz=lambda alt, az: None))
    assert r.status_code == 200, r.get_json()
    assert dash._commanded_slew_radec() == (None, None)


def test_altaz_fallback_slew_forgets_the_old_target():
    dash._remember_commanded_slew(5.2516, 11.5, label="center")

    def refuse(alt, az):
        raise NotImplementedError("no native Alt-Az")

    r = _altaz_slew(SimpleNamespace(begin_slew_altaz=refuse,
                                    begin_slew=lambda ra_h, dec: None))
    assert r.status_code == 200, r.get_json()
    assert dash._commanded_slew_radec() == (None, None)


class _SyncThread:
    def __init__(self, target=None, **k):
        self._target = target

    def start(self):
        self._target()


def test_manual_expose_after_centering_keeps_the_sky_target_for_coadds():
    sky = (109.32363 / 15.0, -3.5)
    _run(_centering([sky, (sky[0], -5.5)]))

    def no_frame(_binning):
        raise ValueError("stop after the guard is set")

    cam = SimpleNamespace(set_binning=no_frame, abort_exposure=lambda: None)
    with patch.object(dash, "_cam", cam), \
            patch.object(dash.threading, "Thread", _SyncThread), \
            patch.object(dash, "_mount_left_target", return_value=False):
        r = dash.app.test_client().post("/api/camera/expose",
                                        json={"duration": 2})
    assert r.status_code == 200, r.get_json()
    assert dash._commanded_slew_radec() == (sky[0], -5.5)   # guard: mount
    ra_h, dec = dash._commanded_sky_radec()                  # coadd: sky
    assert abs(ra_h - sky[0]) < 1e-9 and dec == -3.5


def test_centering_is_refused_once_a_manual_expose_holds_the_camera():
    with dash._state_lock:
        dash._state["camera"]["exposing"] = True
    try:
        with patch.object(dash, "_tel", _Mount()), \
                patch.object(dash, "_cam", SimpleNamespace()), \
                patch.object(dash, "_preview_commands_allowed", return_value=True), \
                patch.object(dash, "_slew_rejection", return_value=None), \
                patch.object(dash.threading, "Thread") as thread:
            r = dash.app.test_client().post(
                "/api/center/run", json={"ra": 7.288, "dec": -3.5})
    finally:
        with dash._state_lock:
            dash._state["camera"]["exposing"] = False
    assert r.status_code == 409
    thread.assert_not_called()
    with dash._center_lock:
        assert not dash._center_state["running"]


def test_sky_target_expires_with_the_guard():
    dash._remember_commanded_slew(5.2516, 11.5, label="center",
                                  sky_ra_h=5.25, sky_dec_deg=12.0)
    with dash._state_lock:
        dash._state["last_commanded_slew"]["ts"] -= 7 * 3600
    assert dash._commanded_slew_radec() == (None, None)
    assert dash._commanded_sky_radec() == (None, None)


class _SlewingMount:
    """Reports Slewing for a few polls, moving from 7.5 h to 8 h."""

    def __init__(self, polls=2):
        self.polls = polls

    def is_slewing(self):
        if self.polls > 0:
            self.polls -= 1
            return True
        return False

    def position(self):
        return (7.5, 0.0) if self.polls > 0 else (8.0, 0.0)


def test_expose_waits_for_a_goto_before_guarding_the_live_position():
    dash._forget_commanded_slew()
    mount = _SlewingMount()

    def no_frame(_binning):
        raise ValueError("stop after the guard is set")

    cam = SimpleNamespace(set_binning=no_frame, abort_exposure=lambda: None)
    with patch.object(dash, "_tel", mount), \
            patch.object(dash, "_cam", cam), \
            patch.object(dash, "_read_mount_radec", side_effect=mount.position), \
            patch.object(dash.threading, "Thread", _SyncThread), \
            patch.object(dash, "_mount_left_target", return_value=False):
        r = dash.app.test_client().post("/api/camera/expose",
                                        json={"duration": 2})
    assert r.status_code == 200, r.get_json()
    assert dash._commanded_slew_radec() == (8.0, 0.0)
