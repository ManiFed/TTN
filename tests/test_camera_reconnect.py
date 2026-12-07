"""Issue #210: a camera that is down while the telescope is up gets retried."""

from unittest.mock import MagicMock

from src import dashboard
from src.node_supervisor import NodeSupervisor


def _supervisor(camera_ok, reconnect):
    return NodeSupervisor(
        load_config=lambda: {},
        devices_connected=lambda: True,
        connect_default=MagicMock(),
        watcher_ok=lambda: True,
        restart_watcher=lambda: True,
        camera_ok=camera_ok,
        reconnect_camera=reconnect,
    )


def test_camera_retried_with_backoff():
    reconnect = MagicMock(return_value=False)
    sup = _supervisor(lambda: False, reconnect)
    for now in (1000, 1010, 1030, 1060, 1090):
        sup._check_camera(now)
    assert reconnect.call_count == 3  # at 1000, 1030, 1090


def test_healthy_camera_left_alone():
    reconnect = MagicMock()
    _supervisor(lambda: True, reconnect)._check_camera(1000)
    reconnect.assert_not_called()


def test_reconnects_only_the_camera(monkeypatch):
    cam, tel = MagicMock(), MagicMock()
    cam.connect.side_effect = [RuntimeError("Alpaca error 1031"), None]
    monkeypatch.setattr(dashboard, "Camera", lambda *a: cam)
    monkeypatch.setattr(dashboard, "_cam", None)
    monkeypatch.setattr(dashboard, "_tel", tel)
    monkeypatch.setattr(dashboard, "_cloud", None)
    monkeypatch.setattr(dashboard, "_manual_disconnect", False)
    monkeypatch.setattr(dashboard, "_load_config",
                        lambda: {"devices": {"camera": {"enabled": True}}})
    monkeypatch.setitem(dashboard._state, "server",
                        {"address": "10.0.0.2", "port": 32323})
    monkeypatch.setitem(dashboard._state, "camera",
                        dict(dashboard._state["camera"], connected=False,
                             exposing=False, error=None))

    assert not dashboard._supervisor_camera_ok()
    assert not dashboard._supervisor_reconnect_camera()
    assert dashboard._state["camera"]["error"]
    assert dashboard._supervisor_reconnect_camera()
    assert dashboard._cam is cam
    assert dashboard._state["camera"]["connected"]
    assert dashboard._supervisor_camera_ok()
    assert not tel.method_calls
