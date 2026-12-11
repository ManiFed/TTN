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


def test_centering_replaces_the_old_commanded_slew():
    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")  # old field
    with patch("alpaca.platesolve.center_on_target_device",
               return_value=_fake_result()):
        dash._center_run_body(109.32363, -3.5, exposure_s=2.0,
                              tolerance_arcmin=2.0, max_iterations=3,
                              settle_s=0.0)
    ra_h, dec = dash._commanded_slew_radec()
    assert abs(ra_h - 109.32363 / 15.0) < 1e-9
    assert dec == -3.5
    assert dash._state["last_commanded_slew"]["label"] == "center"


def test_failed_centering_still_points_the_guard_at_the_new_target():
    from alpaca.platesolve import CenteringError

    dash._remember_commanded_slew(5.2516, 11.5, label="api_slew")
    with patch("alpaca.platesolve.center_on_target_device",
               side_effect=CenteringError("No solution found!")):
        dash._center_run_body(49.64366, -8.5, exposure_s=2.0,
                              tolerance_arcmin=2.0, max_iterations=3,
                              settle_s=0.0)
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
