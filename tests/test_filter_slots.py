"""Which wheel slots photometry measures, and under which AAVSO band.

Photometry used to refuse every frame whose FILTER was not literally the
configured band ("CV") unless photometry.filter_bands mapped it, and the
default config maps nothing. A Seestar stamps FILTER with its wheel slot's
name, so its clear (IR-cut) frames were all thrown out as
``unsupported_filter``. These tests pin the fix: clear slots are CV, filtered
slots are still refused rather than misreported, and the refusal says how to
fix it.
"""

from unittest.mock import MagicMock, patch

import pytest

from src.calibration_identity import (CLEAR_BAND, describe_slots, is_clear_slot,
                                      resolve_band, unsupported_filter_message,
                                      with_filter)

DEFAULT = {"filter_name": "CV"}     # what config.yaml ships with


@pytest.mark.parametrize("slot", ["IR", "IR Cut", "IR-Cut", "IRCUT", "ir_cut",
                                  "UV/IR Cut", "UV-IR Block", "Clear", "L",
                                  "Luminance", "None"])
def test_clear_slots_are_reported_as_cv(slot):
    assert is_clear_slot(slot)
    assert resolve_band(DEFAULT, slot) == ("CV", slot)
    phot = with_filter({"photometry": DEFAULT}, slot)["photometry"]
    assert phot["filter_name"] == "CV" and phot["filter_id"] == slot


@pytest.mark.parametrize("slot", ["LP", "Dark", "Ha", "OIII", "Duo-Band", "R",
                                  "V", "B", "Astro", "IRpass", "UHC"])
def test_filtered_or_unknown_slots_are_still_refused(slot):
    assert not is_clear_slot(slot)
    assert resolve_band(DEFAULT, slot) is None


def test_clear_slots_are_cv_only_when_the_comparisons_are():
    # With real V comparison stars and a real V filter configured, a clear
    # frame is not V and must not be reported as V.
    assert resolve_band({"filter_name": "V"}, "IR Cut") is None
    assert resolve_band({"filter_name": "TG"}, "IR") is None
    assert resolve_band({"filter_name": "cv"}, "IR") == (CLEAR_BAND, "IR")


def test_explicit_filter_bands_win_both_ways():
    phot = {"filter_name": "CV", "filter_bands": {"Astro": "CV", "IR": None,
                                                  "Clear": "", "LP": "none"}}
    assert resolve_band(phot, "Astro") == ("CV", "Astro")
    assert resolve_band(phot, "astro") == ("CV", "astro")
    assert resolve_band(phot, "IR") is None          # opted out
    assert resolve_band(phot, "Clear") is None
    assert resolve_band(phot, "LP") is None
    assert resolve_band(phot, "IR Cut") == ("CV", "IR Cut")   # still built in
    # A slot named exactly the configured band keeps the configured identity.
    assert resolve_band({"filter_name": "CV", "filter_id": "Seestar IR-cut"}, "CV") \
        == ("CV", "Seestar IR-cut")
    assert resolve_band(DEFAULT, "") == ("CV", "CV")


def test_describe_slots_for_a_seestar_wheel():
    assert describe_slots(DEFAULT, ["Dark", "IR", "LP"]) == \
        {"Dark": None, "IR": "CV", "LP": None}
    assert describe_slots(DEFAULT, ["Dark", "IR Cut", "LP"])["IR Cut"] == "CV"
    assert describe_slots(DEFAULT, None) == {}


def test_refusal_says_what_to_add():
    msg = unsupported_filter_message(DEFAULT, "Astro")
    assert "'Astro'" in msg and "filter_bands" in msg and "'Astro': CV" in msg


def test_pipeline_refuses_an_lp_frame_and_measures_nothing(tmp_path):
    pytest.importorskip("astropy")
    import numpy as np
    from astropy.io import fits
    from src.photometry import run_pipeline_ex
    path = tmp_path / "lp.fits"
    hdr = fits.Header()
    hdr["FILTER"] = "LP"
    hdr["OBJECT"] = "SS Cyg"
    fits.PrimaryHDU(np.zeros((16, 16), np.float32), header=hdr).writeto(path)
    measured, rejection = run_pipeline_ex(str(path), {"photometry": dict(DEFAULT)})
    assert measured is None
    assert rejection["reason_code"] == "unsupported_filter"
    assert rejection["detail"]["filter"] == "LP"
    assert rejection["detail"]["reported_as"] is None
    assert "filter_bands" in rejection["message"]


def test_pipeline_gets_past_the_filter_check_for_an_ir_cut_frame(tmp_path):
    pytest.importorskip("astropy")
    import numpy as np
    from astropy.io import fits
    from src.photometry import run_pipeline_ex
    path = tmp_path / "ir.fits"
    hdr = fits.Header()
    hdr["FILTER"] = "IR Cut"
    hdr["OBJECT"] = "SS Cyg"
    fits.PrimaryHDU(np.zeros((16, 16), np.float32), header=hdr).writeto(path)
    _, rejection = run_pipeline_ex(str(path), {"photometry": dict(DEFAULT)})
    # A blank 16x16 frame fails later; what matters is that the filter passed.
    assert rejection is None or rejection["reason_code"] != "unsupported_filter"


# ── The node says what each slot is reported as ───────────────────────────────

@pytest.fixture
def dash():
    pytest.importorskip("flask")
    pytest.importorskip("astropy")
    import src.dashboard as dash
    patches = [patch.dict(dash._state["filterwheel"]),
               patch.object(dash, "_last_good_config",
                            {"photometry": {"filter_name": "CV"}}),
               patch.object(dash, "_unmeasured_filter_warned", set())]
    for p in patches:
        p.start()
    try:
        yield dash
    finally:
        for p in reversed(patches):
            p.stop()


def _wheel(names, position):
    wheel = MagicMock()
    wheel.filter_names.return_value = names
    wheel.position.return_value = position
    return wheel


def test_status_shows_the_band_for_each_slot(dash):
    with patch.object(dash, "_wheel", _wheel(["Dark", "IR", "LP"], 1)):
        dash._read_filter_wheel()
    fw = dash._state["filterwheel"]
    assert fw["reports_as"] == {"Dark": None, "IR": "CV", "LP": None}
    assert fw["name"] == "IR" and fw["current_reports_as"] == "CV"


def test_an_unmeasured_slot_is_warned_about_once(dash, caplog):
    with patch.object(dash, "_wheel", _wheel(["Dark", "IR", "LP"], 2)), \
            caplog.at_level("WARNING", logger="dashboard"):
        dash._read_filter_wheel()
        dash._read_filter_wheel()
    warnings = [r for r in caplog.records if "'LP'" in r.getMessage()]
    assert len(warnings) == 1
    assert "photometry will reject" in warnings[0].getMessage()
    assert dash._state["filterwheel"]["current_reports_as"] is None


def test_a_bad_filter_bands_block_does_not_break_the_wheel_poll(dash):
    with patch.object(dash, "_last_good_config",
                      {"photometry": {"filter_name": "CV", "filter_bands": ["oops"]}}), \
            patch.object(dash, "_wheel", _wheel(["IR"], 0)):
        dash._read_filter_wheel()
    assert dash._state["filterwheel"]["name"] == "IR"


def test_a_failed_wheel_read_clears_the_current_band(dash):
    with patch.object(dash, "_wheel", _wheel(["Dark", "IR", "LP"], 1)):
        dash._read_filter_wheel()
    assert dash._state["filterwheel"]["current_reports_as"] == "CV"
    broken = MagicMock()
    broken.filter_names.side_effect = RuntimeError("wheel went away")
    with patch.object(dash, "_wheel", broken):
        dash._read_filter_wheel()
    fw = dash._state["filterwheel"]
    assert fw["name"] is None and fw["current_reports_as"] is None
