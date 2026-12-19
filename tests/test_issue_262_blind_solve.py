"""Issue #262: when ASTAP finds nothing near the pointing hint, say why.

Starfront 2026-12-11: frames with hundreds of stars failed "No solution
found!" because the mount reported a position about 2 degrees off. A frame
with plenty of round stars now gets one whole-sky search before the solve
gives up, and a failed solve names its likely cause.
"""
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

import src.photometry as phot


def _fake_astap(monkeypatch, codes, stars, solved_at=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        code = codes[len(calls) - 1]
        if code == 0 and solved_at is not None:
            path = cmd[cmd.index("-f") + 1]
            with fits.open(path, mode="update") as hdul:
                hdul[0].header["CRVAL1"], hdul[0].header["CRVAL2"] = solved_at
        return SimpleNamespace(returncode=code,
                               stdout="" if code == 0 else "No solution found!",
                               stderr="")

    monkeypatch.setattr(phot.subprocess, "run", run)
    monkeypatch.setattr(phot, "find_databases", lambda: (None, ["d50"]))
    monkeypatch.setattr(phot, "_count_stars", lambda path: stars)
    return calls


def _frame(tmp_path, trailed=False):
    rng = np.random.default_rng(3)
    data = rng.normal(500, 5, (400, 400)).astype(np.float32)
    yy, xx = np.mgrid[0:400, 0:400]
    for cx, cy in rng.uniform(20, 380, (30, 2)):
        if trailed:
            for step in np.linspace(-6, 6, 13):
                data += 300 * np.exp(-(((xx - cx - step) ** 2) + (yy - cy) ** 2) / 4.0)
        else:
            data += 3000 * np.exp(-(((xx - cx) ** 2) + (yy - cy) ** 2) / 4.0)
    path = tmp_path / "frame.fits"
    fits.PrimaryHDU(data).writeto(path, overwrite=True)
    return str(path)


def test_blind_solve_rescues_a_frame_whose_pointing_hint_is_wrong(tmp_path, monkeypatch):
    frame = _frame(tmp_path)
    calls = _fake_astap(monkeypatch, [1, 1, 0], stars=265, solved_at=(34.367, 44.305))
    result = phot._run_astap_on(frame, 31.62, 44.211, "astap", 10, fov_deg=0.72)
    assert result.ok
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]
    assert "without the pointing hint" in result.message
    assert "2.0°" in result.message  # W And was 2 degrees from the mount's position


def test_sparse_frame_is_not_blind_solved_and_says_too_few_stars(monkeypatch):
    calls = _fake_astap(monkeypatch, [1, 1], stars=8)
    result = phot._run_astap_on("missing.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert not result.ok and len(calls) == 2
    assert "Likely cause: only 8 stars were detected" in result.message


def test_failed_blind_solve_points_at_plate_scale(monkeypatch):
    _fake_astap(monkeypatch, [1, 1, 1], stars=90)
    result = phot._run_astap_on("missing.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert not result.ok
    assert "-r 180" in result.message
    assert "plate scale is likely wrong" in result.message


def test_trailed_stars_skip_the_blind_solve_and_blame_tracking(tmp_path, monkeypatch):
    frame = _frame(tmp_path, trailed=True)
    assert phot._median_star_elongation(frame) >= phot._TRAILED_ELONGATION
    calls = _fake_astap(monkeypatch, [1, 1], stars=60)
    result = phot._run_astap_on(frame, 10, 20, "astap", 10, fov_deg=0.72)
    assert not result.ok and len(calls) == 2
    assert "stars are trailed" in result.message


def test_round_stars_measure_near_one(tmp_path):
    assert phot._median_star_elongation(_frame(tmp_path)) < 1.3


def _crowded_frame(tmp_path, pairs=12, sep=8.0):
    """Round stars (sigma sqrt(2) px) that each have a neighbour sep px away."""
    rng = np.random.default_rng(5)
    data = rng.normal(500, 5, (400, 400)).astype(np.float32)
    yy, xx = np.mgrid[0:400, 0:400]
    for cx, cy in rng.uniform(30, 360, (pairs, 2)):
        for dx in (0.0, sep):
            data += 3000 * np.exp(-(((xx - cx - dx) ** 2) + (yy - cy) ** 2) / 4.0)
    path = tmp_path / "crowded.fits"
    fits.PrimaryHDU(data).writeto(path, overwrite=True)
    return str(path)


def test_neighbouring_star_in_the_cutout_does_not_read_as_trailing(tmp_path):
    # Two round stars eight pixels apart measure ~2.97 as one blob.
    elongation = phot._median_star_elongation(_crowded_frame(tmp_path))
    assert elongation is not None
    assert elongation < 1.3


def test_crowded_round_stars_still_get_the_blind_solve(tmp_path, monkeypatch):
    frame = _crowded_frame(tmp_path)
    calls = _fake_astap(monkeypatch, [1, 1, 0], stars=120, solved_at=(34.0, 44.0))
    result = phot._run_astap_on(frame, 31.62, 44.211, "astap", 10, fov_deg=0.72)
    assert result.ok
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]


def test_trailed_stars_with_a_neighbour_still_measure_as_trailed(tmp_path):
    rng = np.random.default_rng(7)
    data = rng.normal(500, 5, (400, 400)).astype(np.float32)
    yy, xx = np.mgrid[0:400, 0:400]
    for cx, cy in rng.uniform(30, 360, (12, 2)):
        for oy in (0.0, 9.0):  # neighbour trail beside it, off the trail axis
            for step in np.linspace(-6, 6, 13):
                data += 300 * np.exp(-(((xx - cx - step) ** 2) + (yy - cy - oy) ** 2) / 4.0)
    path = tmp_path / "trailed_pairs.fits"
    fits.PrimaryHDU(data).writeto(path, overwrite=True)
    elongation = phot._median_star_elongation(str(path))
    assert elongation is not None and elongation >= phot._TRAILED_ELONGATION


def test_timeout_is_not_given_a_guessed_cause(monkeypatch):
    monkeypatch.setattr(phot, "find_databases", lambda: (None, ["d50"]))
    monkeypatch.setattr(phot, "_count_stars", lambda path: 90)

    def timeout(cmd, **kwargs):
        raise phot.subprocess.TimeoutExpired(cmd, 90)

    monkeypatch.setattr(phot.subprocess, "run", timeout)
    result = phot._run_astap_on("missing.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert "timed out" in result.message and "Likely cause" not in result.message


def _fake_astap_rc2(monkeypatch, codes, stars, solved_at=None):
    """Like _fake_astap, but exit 2 carries ASTAP's 'Only N stars' verdict."""
    calls = _fake_astap(monkeypatch, codes, stars, solved_at)
    inner = phot.subprocess.run

    def run(cmd, **kwargs):
        res = inner(cmd, **kwargs)
        if res.returncode == 2:
            res.stdout = "Only 3 stars found in image.\nAbort No solution found!"
        return res

    monkeypatch.setattr(phot.subprocess, "run", run)
    return calls


def test_exit_2_on_the_retry_still_gets_the_blind_solve(tmp_path, monkeypatch):
    """Starfront 2026-12-18: hinted rc=1, retry rc=2, blind -r 180 skipped (#353)."""
    frame = _frame(tmp_path)
    calls = _fake_astap_rc2(monkeypatch, [1, 2, 0], stars=452, solved_at=(34.367, 44.305))
    result = phot._run_astap_on(frame, 31.62, 44.211, "astap", 10, fov_deg=0.72)
    assert result.ok
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]
    assert "without the pointing hint" in result.message


def test_exit_2_on_the_first_try_still_retries_and_blind_solves(tmp_path, monkeypatch):
    frame = _frame(tmp_path)
    calls = _fake_astap_rc2(monkeypatch, [2, 2, 0], stars=488, solved_at=(34.367, 44.305))
    result = phot._run_astap_on(frame, 31.62, 44.211, "astap", 10, fov_deg=0.72)
    assert result.ok
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]


def test_other_exit_2_errors_do_not_trigger_more_solves(monkeypatch):
    calls = _fake_astap(monkeypatch, [2], stars=400)
    inner = phot.subprocess.run

    def run(cmd, **kwargs):
        res = inner(cmd, **kwargs)
        res.stdout = "Error: cannot open file"
        return res

    monkeypatch.setattr(phot.subprocess, "run", run)
    result = phot._run_astap_on("missing.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert not result.ok and len(calls) == 1
