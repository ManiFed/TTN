"""Autofocus must not treat a star-poor frame as a sharp one.

On the simulator night of 2026-12-11 the sweep's far end produced frames with
no detectable stars. The FWHM estimator answered with its 4.0 px photometry
fallback, that beat every real measurement, and autofocus parked the focuser
where no stars show, so every later frame was blank.
"""
import math

import numpy as np
import pytest

from alpaca.autofocus import autofocus_device, AUTOFOCUS_MIN_STARS
from src.photometry import _estimate_fwhm

BEST = 1580
H, W = 400, 400
STARS = [(60 + 70 * (i % 5), 60 + 70 * (i // 5)) for i in range(20)]


def _frame(fwhm_px, n_stars, seed=0):
    rng = np.random.default_rng(seed)
    img = rng.normal(1000.0, 10.0, size=(H, W))
    yy, xx = np.mgrid[0:H, 0:W]
    sigma = fwhm_px / 2.355
    for (y, x) in STARS[:n_stars]:
        img += 4000.0 * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma ** 2))
    return img


class FakeFocuser:
    def __init__(self, pos):
        self.pos = pos

    def position(self):
        return self.pos

    def move(self, p):
        self.pos = p


class FakeCamera:
    """Stars blur and fade with defocus; far out of focus none are found."""

    def __init__(self, focuser):
        self.focuser = focuser

    def expose(self, *_a, **_k):
        pass

    def image_array(self, timeout=None):
        d = abs(self.focuser.pos - BEST)
        if d >= 250:
            img = _frame(3.0, 0)          # nothing detectable
        else:
            # At Seestar scale the sharpest real FWHM is still above the old
            # 4.0 px fallback, which is what let the fallback win.
            img = _frame(4.6 + d / 100 * 3.0, 20)
        return img.T  # ALPACA ImageArray is column-major


def test_sweep_ignores_frames_without_stars():
    foc = FakeFocuser(1330)  # start well off focus, as in the sim night
    res = autofocus_device(foc, FakeCamera(foc), settle_s=0, step_size=50,
                           steps_per_side=5)
    no_star = [s for s in res.samples if abs(s.position - BEST) >= 250]
    assert no_star and all(s.fwhm is None for s in no_star)
    assert abs(res.best_position - BEST) <= 50
    assert foc.pos == res.best_position


def test_too_few_stars_reads_as_no_measurement():
    two = _frame(3.0, 2)
    assert math.isnan(_estimate_fwhm(two, fallback_px=float("nan"),
                                     min_sources=AUTOFOCUS_MIN_STARS))
    # photometry's default behaviour is unchanged
    assert _estimate_fwhm(_frame(3.0, 0)) == 4.0


def test_all_blank_sweep_fails_and_restores_start():
    class Blank(FakeCamera):
        def image_array(self, timeout=None):
            return _frame(3.0, 0).T

    foc = FakeFocuser(1500)
    with pytest.raises(Exception, match="no stars") as info:
        autofocus_device(foc, Blank(foc), settle_s=0, steps_per_side=2)
    assert foc.pos == 1500
    assert info.value.restored is True
    assert "returned to start position 1500" in str(info.value)


def test_all_blank_sweep_reports_failed_restore():
    from alpaca.autofocus import AutofocusError, run_autofocus

    moves = []

    def move(p):
        moves.append(p)
        if len(moves) > 5:  # the return move after a 5-point sweep
            raise RuntimeError("focuser refused move")

    with pytest.raises(AutofocusError) as info:
        run_autofocus(move, lambda: None, start_position=1500, step_size=10,
                      steps_per_side=2, settle_s=0)
    assert info.value.restored is False
    assert "could not confirm" in str(info.value)
    assert "focuser refused move" in info.value.restore_error


def test_all_blank_sweep_reports_mismatched_readback():
    from alpaca.autofocus import AutofocusError, run_autofocus

    pos = {"p": 1500}

    def move(p):
        pos["p"] = p if p != 1500 else 1600  # return move lands elsewhere

    with pytest.raises(AutofocusError) as info:
        run_autofocus(move, lambda: None, start_position=1500, step_size=10,
                      steps_per_side=2, settle_s=0, position_fn=lambda: pos["p"])
    assert info.value.restored is False
    assert "1600" in info.value.restore_error
