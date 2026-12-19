"""Issue #343: node_nudge must move by the requested size and accept
the direction words its description lists."""
from unittest.mock import MagicMock, patch

import pytest

import src.dashboard as dash


def _nudge(body, dec=40.0):
    tel = MagicMock()
    tel.ra.return_value = 5.0
    tel.dec.return_value = dec
    with patch.object(dash, "_tel", tel), \
            patch.object(dash, "_science_capture_active", return_value=False), \
            patch.object(dash, "_slew_rejection", return_value=None), \
            patch.object(dash, "_remember_commanded_slew"), \
            dash.app.test_request_context(
                "/api/telescope/nudge", method="POST", json=body):
        result = dash.api_nudge()
    resp, status = result if isinstance(result, tuple) else (result, 200)
    return status, resp.get_json(), tel


@pytest.mark.parametrize("key", ["arcsec", "step"])
def test_moves_by_requested_size(key):
    status, out, tel = _nudge({"direction": "N", key: 1200})
    assert status == 200
    assert out["arcsec"] == pytest.approx(1200)
    assert tel.begin_slew.call_args[0][1] == pytest.approx(40.0 + 1200 / 3600)


@pytest.mark.parametrize("word,letter", [
    ("north", "N"), ("South", "S"), ("EAST", "E"), ("west", "W")])
def test_accepts_direction_words(word, letter):
    status, out, _ = _nudge({"direction": word})
    assert status == 200
    assert out["direction"] == letter
    assert out["arcsec"] == pytest.approx(60)


def test_reports_size_cut_short_at_the_pole():
    status, out, _ = _nudge({"direction": "N", "arcsec": 1200}, dec=89.9)
    assert status == 200
    assert out["arcsec"] == pytest.approx(360)


@pytest.mark.parametrize("body", [
    {"direction": "up"}, {"direction": None}, {"direction": "N", "arcsec": 7200},
    {"direction": "N", "arcsec": None}])
def test_rejects_bad_input(body):
    status, _, tel = _nudge(body)
    assert status == 400
    tel.begin_slew.assert_not_called()
