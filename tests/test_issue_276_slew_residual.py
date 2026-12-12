"""#276: the post-slew residual monitor reports the mount-reported endpoint,
and refuses to report settlement from an invalid readback."""
import logging
import math
from unittest.mock import MagicMock, patch

from src import dashboard as dash


def _fake_tel(ra, dec, slewing=(True, False, False)):
    tel = MagicMock()
    tel._c._get.side_effect = list(slewing) + [False] * 10
    tel.ra.return_value = ra
    tel.dec.return_value = dec
    return tel


def _run(tel, caplog):
    with patch.object(dash, "_tel", tel), patch.object(dash, "_slew_gen", 7), \
            patch("src.dashboard.time.sleep"), caplog.at_level(logging.INFO):
        dash._monitor_slew_residual(2.0, 40.0, slew_gen=7, telescope=tel)
    return caplog.text


def test_reports_settled_residual(caplog):
    text = _run(_fake_tel(2.0, 40.0), caplog)
    assert "Slew settled" in text


def test_nan_readback_is_unavailable_not_settled(caplog):
    text = _run(_fake_tel(math.nan, 40.0), caplog)
    assert "Slew settled" not in text
    assert "invalid position readback" in text


def test_out_of_range_dec_is_unavailable(caplog):
    text = _run(_fake_tel(2.0, 123.0), caplog)
    assert "Slew settled" not in text
    assert "invalid position readback" in text
