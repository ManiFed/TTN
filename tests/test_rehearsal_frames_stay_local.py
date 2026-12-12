"""A frame saved during an AAVSO rehearsal stays local however it is
processed later: no cloud upload, and AAVSO files only as a dry run, even
after NodeAgent restarts with the cloud on or dry_run off."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from astropy.io import fits

import src.dashboard as dash


def _good_result():
    return {
        "target_name": "SS Cyg", "bjd": 2461000.5, "magnitude": 11.9,
        "uncertainty": 0.02, "snr": 80.0, "quality_flag": "good",
        "quality_reasons": [], "sky_mag": None,
        "ra_deg": 325.68, "dec_deg": 43.59,
    }


def _frame(tmp_path, rehearsal):
    path = tmp_path / "ss_cyg.fits"
    hdr = fits.Header()
    hdr["OBJECT"] = "SS Cyg"
    if rehearsal:
        hdr[dash.REHEARSAL_FITS_KEY] = True
    fits.PrimaryHDU(data=np.zeros((4, 4), np.float32), header=hdr).writeto(path)
    return str(path)


def _process(path):
    """A live config: cloud on, dry_run off, signed in."""
    cfg = {"aavso": {"observer_code": "EGBA", "dry_run": False,
                     "username": "u", "password": "p"},
           "cloud": {"enabled": True}, "photometry": {}}
    cloud = MagicMock()
    submit = MagicMock(return_value={
        "status": "dry_run", "accepted": 0, "rejected": 0,
        "file_path": "/tmp/x.txt", "message": ""})
    with patch("src.photometry.run_pipeline_ex",
               return_value=(_good_result(), None)), \
            patch.object(dash, "_load_config", return_value=cfg), \
            patch.object(dash, "_export_fits", return_value=None), \
            patch.object(dash, "_maybe_aavso_submit", submit), \
            patch.object(dash, "_cloud_conditions", return_value={}), \
            patch.object(dash, "_cloud", cloud):
        dash._run_photometry_bg(path)
    return cloud, submit


def test_rehearsal_frame_never_reaches_the_cloud_or_a_live_post(tmp_path):
    cloud, submit = _process(_frame(tmp_path, rehearsal=True))
    cloud.submit_measurement.assert_not_called()
    cloud.upload_aavso_txt.assert_not_called()
    cloud.submit_survey.assert_not_called()
    submit.assert_called_once()
    assert submit.call_args[0][1]["aavso"]["dry_run"] is True


def test_ordinary_frame_still_goes_to_the_cloud(tmp_path):
    cloud, submit = _process(_frame(tmp_path, rehearsal=False))
    cloud.submit_measurement.assert_called_once()
    cloud.upload_aavso_txt.assert_called_once()
    assert submit.call_args[0][1]["aavso"]["dry_run"] is False


def test_rehearsal_survey_frame_stays_local(tmp_path):
    cloud = MagicMock()
    sources = [{"ra": 1.0, "dec": 2.0}]
    with patch.object(dash, "_run_survey_pipeline",
                      return_value={"survey_sources": sources, "fits_file": "x"}), \
            patch.object(dash, "_cloud", cloud):
        dash._run_survey_only("x.fits", {}, local_only=True)
    cloud.submit_survey.assert_not_called()


def test_coadd_written_during_a_rehearsal_is_tagged(tmp_path):
    seen = {}

    def write_fits(dest, fname, header_cards=None):
        seen.update(header_cards or {})
        return True

    stacker = SimpleNamespace(frames_stacked=3, filter_name=None,
                              write_fits=write_fits)
    with patch.object(dash, "_fits_export_dir", return_value=str(tmp_path)), \
            patch.object(dash, "_rehearsal_active", return_value=True), \
            patch.object(dash, "_cam", None):
        dash._export_live_stack_science(stacker, target_name="SS Cyg",
                                        enqueue=False)
    assert seen.get(dash.REHEARSAL_FITS_KEY) is True


def test_rehearsal_active_follows_preflight():
    cfg = {"aavso": {"observer_code": "EGBA", "dry_run": True,
                     "rehearsal": True}, "cloud": {"enabled": False}}
    with patch.object(dash, "_load_config", return_value=cfg), \
            patch.object(dash, "_cloud", None):
        assert dash._rehearsal_active() is True
    with patch.object(dash, "_load_config", return_value=cfg), \
            patch.object(dash, "_cloud", MagicMock()):
        assert dash._rehearsal_active() is False
