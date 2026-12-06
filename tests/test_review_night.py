"""Captured-frame review must preserve quality gates and never POST."""
import shutil

import pytest

from scripts.review_night import digest, review
from tests.validation.synthimg import make_scene


def test_night_runs_real_pipeline_and_only_drafts_clean_frames(tmp_path, monkeypatch):
    import src.aavso_submission as submission

    def no_post(*args, **kwargs):
        pytest.fail("night review attempted a live submission")

    monkeypatch.setattr(submission, "_post_to_webobs", no_post)
    clean = make_scene(str(tmp_path), name="clean", seed=1)
    dark = make_scene(str(tmp_path), name="dark", seed=2, imagetyp="DARK")
    saturated = make_scene(str(tmp_path), name="saturated", seed=900,
                           target_mag=8.0, clip_adu=3000)
    duplicate = tmp_path / "duplicate.fits"
    shutil.copyfile(clean.fits_path, duplicate)
    bad = tmp_path / "broken.fits"
    bad.write_text("not FITS")
    from pathlib import Path
    cfg = clean.config()
    cfg["aavso"] = {"dry_run": False, "username": "user", "password": "secret"}
    report = review([
        (Path(clean.fits_path), cfg), (duplicate, cfg),
        (Path(dark.fits_path), dark.config()),
        (Path(saturated.fits_path), saturated.config(saturation_adu=3000)),
        (bad, cfg),
    ], tmp_path / "review", "TEST", synthetic=True)
    assert report["counts"] == dict(candidate=1, duplicate=1, rejected=2,
                                     held_quality=1, held_format=0, error=0)
    assert not report["submitted"] and not report["submission_ready"]
    assert "secret" not in (tmp_path / "review/results.json").read_text()
    draft = report["frames"][0]["draft"]
    assert draft["status"] == "dry_run"
    assert "#DATE=HJD" in Path(draft["file_path"]).read_text()
    assert len(report["frames"][0]["catalog_sha256"]) == 64
    assert digest(Path(clean.fits_path)) == report["frames"][0]["sha256"]
    assert report["frames"][0]["processed_path"] != clean.fits_path
    assert cfg["aavso"]["dry_run"] is False


def test_empty_night_cannot_claim_candidates_and_rerun_cannot_keep_stale_drafts(tmp_path):
    out = tmp_path / "review"
    report = review([], out, "TEST")
    assert not report["has_candidates"]
    with pytest.raises(FileExistsError):
        review([], out, "TEST")


def test_unreadable_input_is_recorded_without_aborting_night(tmp_path):
    report = review([(tmp_path / "missing.fits", {})], tmp_path / "review", "TEST")
    assert report["counts"]["error"] == 1
    assert not report["has_candidates"]


def test_review_does_not_record_characterization(tmp_path, monkeypatch):
    """Rehearsals must not feed synthetic optics into the node's real state."""
    from src import photometry

    calls = []
    monkeypatch.setattr(photometry, "_record_characterization",
                        lambda *a, **k: calls.append(a))

    def fake_pipeline(path, cfg):
        photometry._record_characterization(None, 1, 1, 1.0, [])
        return None, "stub"

    monkeypatch.setattr("scripts.review_night.run_pipeline_ex", fake_pipeline)
    f = tmp_path / "a.fits"
    f.write_bytes(b"x")
    review([(f, {})], tmp_path / "out", "TEST")
    assert calls == []
    # and the real hook is restored afterwards
    photometry._record_characterization(None, 1, 1, 1.0, [])
    assert len(calls) == 1
