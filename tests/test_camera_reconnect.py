"""Issue #210: a camera that is down while the telescope is up gets retried."""

from unittest.mock import MagicMock
import threading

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



def test_failed_old_server_retry_does_not_overwrite_new_camera_state(monkeypatch):
    cam = MagicMock()

    def fail_after_server_switch():
        dashboard._state["server"] = {"address": "10.0.0.3", "port": 32323}
        raise RuntimeError("old server timed out")

    cam.connect.side_effect = fail_after_server_switch
    monkeypatch.setattr(dashboard, "Camera", lambda *a: cam)
    monkeypatch.setattr(dashboard, "_cam", MagicMock())
    monkeypatch.setattr(dashboard, "_cloud", None)
    monkeypatch.setattr(dashboard, "_manual_disconnect", False)
    monkeypatch.setattr(dashboard, "_load_config",
                        lambda: {"devices": {"camera": {"enabled": True}}})
    monkeypatch.setitem(dashboard._state, "server",
                        {"address": "10.0.0.2", "port": 32323})
    monkeypatch.setitem(dashboard._state, "camera",
                        dict(dashboard._state["camera"], connected=True, error=None))

    assert not dashboard._supervisor_reconnect_camera()
    assert dashboard._state["camera"]["connected"]
    assert dashboard._state["camera"]["error"] is None


def test_pending_retry_is_released_after_manual_disconnect(monkeypatch):
    cam = MagicMock()

    def disconnect_while_connecting():
        dashboard._manual_disconnect = True

    cam.connect.side_effect = disconnect_while_connecting
    monkeypatch.setattr(dashboard, "Camera", lambda *a: cam)
    monkeypatch.setattr(dashboard, "_cam", None)
    monkeypatch.setattr(dashboard, "_cloud", None)
    monkeypatch.setattr(dashboard, "_manual_disconnect", False)
    monkeypatch.setattr(dashboard, "_load_config",
                        lambda: {"devices": {"camera": {"enabled": True}}})
    monkeypatch.setitem(dashboard._state, "server",
                        {"address": "10.0.0.2", "port": 32323})

    assert not dashboard._supervisor_reconnect_camera()
    cam.disconnect.assert_called_once()
    assert dashboard._cam is None


def test_camera_retry_waits_for_device_lock(monkeypatch):
    lock = threading.RLock()
    entered = threading.Event()
    cam = MagicMock()
    monkeypatch.setattr(dashboard, "_device_lock", lock)
    monkeypatch.setattr(dashboard, "Camera",
                        lambda *a: (entered.set() or cam))
    monkeypatch.setattr(dashboard, "_cam", None)
    monkeypatch.setattr(dashboard, "_cloud", None)
    monkeypatch.setattr(dashboard, "_manual_disconnect", False)
    monkeypatch.setattr(dashboard, "_load_config",
                        lambda: {"devices": {"camera": {"enabled": True}}})
    monkeypatch.setitem(dashboard._state, "server",
                        {"address": "10.0.0.2", "port": 32323})

    with lock:
        worker = threading.Thread(target=dashboard._supervisor_reconnect_camera)
        worker.start()
        assert not entered.wait(0.05)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert entered.is_set()
