"""Safety status follows a park or unpark commanded through the node (#342)."""

from unittest.mock import MagicMock, patch

import pytest

import src.dashboard as dash
from alpaca.safety_manager import SafetyManager


@pytest.fixture
def node():
    tel = MagicMock()
    tel.park.return_value = "parked"
    tel.is_parked.return_value = True
    tel.last_park_detail = None
    safety = SafetyManager(config={})
    safety.attach_telescope(tel)
    with patch.object(dash, "_tel", tel), \
            patch.object(dash, "_safety_mgr", safety), \
            patch.dict(dash._state["telescope"]):
        yield dash.app.test_client(), tel, safety


def _join(name):
    import threading
    for thread in threading.enumerate():
        if thread.name == name:
            thread.join(timeout=5)


def test_park_route_updates_safety_status(node):
    client, _tel, safety = node
    resp = client.post("/api/telescope/park")
    assert resp.get_json()["parked"] is True
    assert safety.status()["parked"] is True


def test_unpark_route_updates_safety_status(node):
    client, tel, safety = node
    client.post("/api/telescope/park")
    tel.is_parked.return_value = False
    client.post("/api/telescope/unpark")
    _join("tel-unpark")
    assert safety.status()["parked"] is False


def test_arm_close_updates_safety_status(node):
    client, tel, safety = node
    tel.arm_position.return_value = 1
    with patch.object(dash, "_seestar_arm", tel):
        resp = client.post("/api/arm/close")
    _join("seestar-arm")
    assert resp.status_code == 200
    assert safety.status()["parked"] is True


def test_other_telescope_is_ignored(node):
    _client, _tel, safety = node
    safety.record_park_state(MagicMock(), True)
    assert safety.status()["parked"] is False
