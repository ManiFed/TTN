#!/usr/bin/env python3
"""Centering stops when a correction makes the pointing error worse (#348).

On 2026-12-18 SS Cyg centering went from 766.5' off to 1042.4' off after one
correction and kept going until it was cancelled by hand.
"""

from __future__ import annotations

from unittest.mock import patch

from alpaca.platesolve import CenterResult, center_on_target
from src import dashboard

TARGET = (325.68, 43.59)


def _run(misses_arcmin, **kw):
    """Center with solves that miss the target by the given Dec offsets."""
    misses = iter(misses_arcmin)
    slews = []

    def solve(*_a):
        miss = next(misses)
        return None if miss is None else (TARGET[0], TARGET[1] - miss / 60.0)

    result = center_on_target(
        lambda ra_h, dec: slews.append((ra_h, dec)), lambda: object(), solve,
        *TARGET, settle_s=0, **kw)
    return result, slews


def test_worse_correction_stops_the_run():
    result, slews = _run([766.5, 1042.4], max_iterations=4)
    assert not result.success
    assert len(slews) == 2  # no third goto
    assert "766.5" in result.message and "1042.4" in result.message
    assert result.as_dict()["message"] == result.message


def test_failed_solve_between_does_not_hide_divergence():
    result, slews = _run([766.5, None, 1042.4], max_iterations=4)
    assert len(slews) == 3
    assert result.message


def test_jitter_within_tolerance_keeps_going():
    result, _ = _run([4.0, 5.0, 1.0], max_iterations=4)
    assert result.success
    assert result.message is None


def test_worse_after_a_sync_stops_the_run():
    syncs = []
    result, slews = _run([766.5, 1042.4], max_iterations=4,
                         sync_fn=lambda *a: syncs.append(a))
    assert len(syncs) == 1
    assert len(slews) == 2
    assert result.message


def test_stop_reason_is_in_center_status():
    message = "Centering stopped because the pointing error increased"
    fake = CenterResult(False, *TARGET, TARGET[0], 26.0, 1042.4, [], message)
    saved = dict(dashboard._center_state)
    try:
        with patch("alpaca.platesolve.center_on_target_device", return_value=fake), \
                patch.object(dashboard, "_load_config", return_value={}):
            dashboard._center_state.update({"running": False})
            dashboard._run_centering_bg(*TARGET, 1.0, 3.0, 4, 0)
        status = dashboard.app.test_client().get("/api/center/status").get_json()
    finally:
        dashboard._center_state.clear()
        dashboard._center_state.update(saved)
    assert status["error"] == message
    assert status["result"]["message"] == message
    assert status["state"] == "done"
