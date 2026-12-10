"""Noise must not be published, and a node with a lost key must recover."""
import threading
import time
from unittest.mock import MagicMock, patch

import requests

from src import cloud_communicator as cc


def _node(tmp_path, monkeypatch, stored=None):
    stored = {} if stored is None else stored
    monkeypatch.setattr(cc.credential_store, "get_password", stored.get)
    node = cc.CloudCommunicator.__new__(cc.CloudCommunicator)
    node._node_id, node._api_key, node._recovery_token = "node_old", "", ""
    node._creds_lock = threading.RLock()
    node._register_next_attempt = 0.0
    node._register_failures = 0
    node.status = {}
    node._telemetry_event = MagicMock()
    node._save_state = MagicMock()
    node._sync_credential_store_status = MagicMock()
    node._post = MagicMock()
    return node


def test_lost_key_never_registers_a_second_node(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch)
    assert node._ensure_registered() is False
    assert node._ensure_registered() is False
    node._post.assert_not_called()
    assert node.node_id == "node_old"
    assert "setup" in node.status["error"]
    assert node._register_next_attempt > time.monotonic()
    node._telemetry_event.assert_called_once()


def test_key_that_is_readable_again_is_restored(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch, {cc._KEYRING_ACCOUNT: "key"})
    assert node._ensure_registered() is True
    assert node.credentials() == ("node_old", "key")


def test_recovery_token_rekeys_the_same_node(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch, {cc._KEYRING_ACCOUNT_RECOVERY: "tok"})
    node._url = "https://cloud.invalid"
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"api_key": "new", "recovery_token": "tok2"}
    with patch("requests.post", return_value=resp):
        assert node._ensure_registered() is True
    assert node.credentials() == ("node_old", "new")


def test_user_setup_can_start_a_new_identity(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch)
    node.forget_lost_identity()
    assert node.node_id == ""


def test_working_identity_is_never_forgotten(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch)
    node._api_key = "key"
    node.forget_lost_identity()
    assert node.node_id == "node_old"


def test_setup_retries_despite_backoff(tmp_path, monkeypatch):
    stored = {}
    node = _node(tmp_path, monkeypatch, stored)
    node._ensure_registered()
    stored[cc._KEYRING_ACCOUNT] = "key"  # keychain came back
    assert node.forget_lost_identity() is True
    assert node.credentials() == ("node_old", "key")


def test_setup_keeps_identity_when_cloud_is_unreachable(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch, {cc._KEYRING_ACCOUNT_RECOVERY: "tok"})
    node._url = "https://cloud.invalid"
    with patch("requests.post", side_effect=requests.ConnectionError()):
        assert node.forget_lost_identity() is False
    assert node.node_id == "node_old"


def test_pairing_waits_for_recovery_in_flight(tmp_path, monkeypatch):
    node = _node(tmp_path, monkeypatch)
    other = threading.Thread(
        target=node.install_credentials, args=("node_b", "key_b"),
        kwargs={"allow_identity_change": True})
    with node._creds_lock:
        other.start()
        other.join(0.2)
        assert node.node_id == "node_old"
    other.join(5)
    assert node.credentials() == ("node_b", "key_b")
