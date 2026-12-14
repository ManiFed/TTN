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

import pytest

import src.dashboard as dash


@pytest.fixture(autouse=True)
def _no_leftover_slew_record():
    """Leave no goto record (a pending Alt-Az one makes an expose wait)."""
    yield
    dash._forget_commanded_slew()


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


def _export_coadd(tmp_path):
    """Export a one-frame coadd; returns (FITS header cards, photometry kwargs)."""
    written = {}
    stacker = SimpleNamespace(
        frames_stacked=1, filter_name=None,
        write_fits=lambda d, f, header_cards=None:
            written.update(header_cards or {}) or True)
    enqueued = {}
    with patch.object(dash, "_fits_export_dir", return_value=str(tmp_path)), \
            patch.object(dash, "_cam", None), \
            patch.object(dash, "_enqueue_photometry",
                         side_effect=lambda path, **k: enqueued.update(k)):
        assert dash._export_live_stack_science(stacker, target_name="V1")
    return written, enqueued


def test_coadd_after_centering_and_manual_expose_uses_the_sky_target(tmp_path):
    """Centering → manual expose → coadd: the FITS header and the photometry
    position are the star, not the offset-corrected mount position."""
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
    cards, phot = _export_coadd(tmp_path)
    assert abs(cards["RA"] - 109.32363) < 1e-6 and cards["DEC"] == -3.5
    assert abs(phot["ra_deg"] - 109.32363) < 1e-6 and phot["dec_deg"] == -3.5


def test_failed_centering_gives_a_coadd_no_coordinates(tmp_path):
    """A centering that never confirmed the field must not stamp its target
    on a coadd; the guard still keeps its last goto."""
    from alpaca.platesolve import CenteringError

    _run(_centering([(8.0, 0.0)], raises=CenteringError("No solution found!")))
    assert dash._commanded_slew_radec() == (8.0, 0.0)
    cards, phot = _export_coadd(tmp_path)
    assert "RA" not in cards and "DEC" not in cards
    assert phot["ra_deg"] is None and phot["dec_deg"] is None


class _PausingDict(dict):
    """A dict whose ``get(key)`` pauses once in the named thread, so the other
    request runs between that read and whatever its caller does next."""

    def __init__(self, src, key, thread_name, reached):
        super().__init__(src)
        self._key, self._thread, self._reached = key, thread_name, reached

    def get(self, k, d=None):
        import threading as _th
        v = super().get(k, d)
        if (k == self._key and _th.current_thread().name == self._thread
                and not self._reached.is_set()):
            self._reached.set()
            _th.Event().wait(0.3)
        return v


def _start_together(first):
    """Start /api/center/run and /api/camera/expose so the second arrives
    while the first sits between its check of the other and its own claim.
    Returns ({route: status}, number of worker threads started)."""
    import threading as real_threading

    RealThread = real_threading.Thread   # dash.threading is this module
    reached = real_threading.Event()
    started = []

    class _Recorder:
        def __init__(self, target=None, **k):
            self.target = target

        def start(self):
            started.append(self.target)

    results = {}

    def center():
        if first != "center":
            reached.wait(2)
        results["center"] = dash.app.test_client().post(
            "/api/center/run", json={"ra": 7.288, "dec": -3.5}).status_code

    def expose():
        if first != "expose":
            reached.wait(2)
        results["expose"] = dash.app.test_client().post(
            "/api/camera/expose", json={"duration": 2}).status_code

    camera, center_state = dash._state["camera"], dash._center_state
    if first == "center":   # pause after centering reads the expose latch
        paused = patch.dict(dash._state, {"camera": _PausingDict(
            camera, "exposing", "center", reached)})
    else:                   # pause after the expose reads centering's state
        paused = patch.object(dash, "_center_state", _PausingDict(
            center_state, "running", "expose", reached))
    try:
        with paused, \
                patch.object(dash, "_tel", _Mount()), \
                patch.object(dash, "_cam", SimpleNamespace()), \
                patch.object(dash, "_preview_commands_allowed", return_value=True), \
                patch.object(dash, "_slew_rejection", return_value=None), \
                patch.object(dash.threading, "Thread", _Recorder):
            workers = [RealThread(target=center, name="center"),
                       RealThread(target=expose, name="expose")]
            for w in workers:
                w.start()
            for w in workers:
                w.join(5)
    finally:
        with dash._center_lock:
            dash._center_state["running"] = False
        with dash._state_lock:
            dash._state["camera"]["exposing"] = False
    return results, len(started)


def test_expose_arriving_mid_centering_start_is_refused():
    results, started = _start_together("center")
    assert results["center"] in (200, 202), results
    assert results["expose"] == 409, results
    assert started == 1


def test_centering_arriving_mid_expose_start_is_refused():
    results, started = _start_together("expose")
    assert results["expose"] == 200, results
    assert results["center"] == 409, results
    assert started == 1


def test_internal_centering_leaves_a_manual_expose_alone():
    """Photometry recovery centering checks the expose latch under the same
    lock it claims its run with."""
    with dash._state_lock:
        dash._state["camera"]["exposing"] = True
    try:
        with patch.object(dash, "_center_run_body") as body, \
                pytest.raises(RuntimeError, match="Science capture active"):
            dash._run_centering_bg(109.3, -3.5, 2.0, 2.0, 3, 0.0)
    finally:
        with dash._state_lock:
            dash._state["camera"]["exposing"] = False
    body.assert_not_called()
    with dash._center_lock:
        assert not dash._center_state["running"]


class _LaggingMount:
    """A driver that never reports Slewing; ``where(t)`` gives the position
    t seconds after the goto was accepted."""

    def __init__(self, where):
        import time as _t
        self.t0 = _t.monotonic()
        self.where = where

    def is_slewing(self):
        return False

    def position(self):
        import time as _t
        return self.where(_t.monotonic() - self.t0)


def _expose_after_altaz_goto(mount):
    def no_frame(_binning):
        raise ValueError("stop after the guard is set")

    cam = SimpleNamespace(set_binning=no_frame, abort_exposure=lambda: None)
    dash._remember_commanded_slew(5.2516, 11.5, label="center")
    r = _altaz_slew(SimpleNamespace(begin_slew_altaz=lambda alt, az: None))
    assert r.status_code == 200, r.get_json()
    with dash._state_lock:
        dash._state["telescope"]["slewing"] = False   # a poller read cleared it
    with patch.object(dash, "_tel", mount), \
            patch.object(dash, "_cam", cam), \
            patch.object(dash, "_read_mount_radec", side_effect=mount.position), \
            patch.object(dash, "_PENDING_GOTO_SETTLE_S", 0.3), \
            patch.object(dash, "_STILL_CHECK_INTERVAL_S", 0.1), \
            patch.object(dash.threading, "Thread", _SyncThread), \
            patch.object(dash, "_mount_left_target", return_value=False):
        r = dash.app.test_client().post("/api/camera/expose",
                                        json={"duration": 2})
    assert r.status_code == 200, r.get_json()


def test_expose_waits_out_a_goto_the_driver_has_not_reported_yet():
    """Right after an Alt-Az goto the mount hasn't moved and the driver says
    it isn't slewing. The guard must not take that starting point."""
    mount = _LaggingMount(lambda t: (7.5, 0.0) if t < 0.2 else (8.0, 0.0))
    _expose_after_altaz_goto(mount)
    assert dash._commanded_slew_radec() == (8.0, 0.0)


def test_expose_waits_until_an_altaz_goto_stops_moving():
    """The driver never reports Slewing while the mount is still moving."""
    mount = _LaggingMount(
        lambda t: (7.5 + 0.5 * min(1.0, max(0.0, t - 0.2) / 0.6), 0.0))
    _expose_after_altaz_goto(mount)
    assert dash._commanded_slew_radec() == (8.0, 0.0)


def test_goto_accepted_after_the_wait_and_holding_the_lock_is_waited_out():
    """A goto accepted just after the stillness wait returns can hold the
    device lock past the settle time. The guard must not count that goto as
    settled; it waits until the mount has stopped at the goto's target."""
    import threading as _th
    import time as _t

    t_goto = {}

    def where():
        if "t" not in t_goto:
            return 7.0, 0.0
        t = _t.monotonic() - t_goto["t"]
        return 7.0 + min(1.0, max(0.0, t - 0.5) / 0.6), 0.0

    mount = SimpleNamespace(is_slewing=lambda: False)
    real_wait = dash._wait_mount_still
    calls = []

    def goto_holding_lock(locked):
        with dash._device_lock:
            dash._mark_pending_goto("horizon_scan")
            t_goto["t"] = _t.monotonic()
            locked.set()
            _t.sleep(0.5)   # driver call longer than the settle time

    def wait_then_goto(**kw):
        result = real_wait(**kw)
        if not calls:
            calls.append(1)
            locked = _th.Event()
            _th.Thread(target=goto_holding_lock, args=(locked,),
                       daemon=True).start()
            locked.wait(2)
        return result

    dash._forget_commanded_slew()
    with dash._state_lock:
        dash._state["telescope"]["slewing"] = False
    with patch.object(dash, "_tel", mount), \
            patch.object(dash, "_read_mount_radec", side_effect=where), \
            patch.object(dash, "_PENDING_GOTO_SETTLE_S", 0.3), \
            patch.object(dash, "_STILL_CHECK_INTERVAL_S", 0.1), \
            patch.object(dash, "_wait_mount_still", side_effect=wait_then_goto):
        ra, dec, err = dash._capture_live_guard(timeout_s=10)
    assert err is None
    assert (ra, dec) == (8.0, 0.0)
