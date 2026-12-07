"""First-run discovery (offer, never auto-connect), and the setup assistant's endpoints."""

import unittest
from unittest.mock import MagicMock

from flask import Flask

from src import setup_assistant
from src.node_supervisor import NodeSupervisor
from telescope_mcp import guest_link

SCOPE = {"address": "192.168.1.9", "port": 32323, "device_name": "Seestar S50"}


class FirstRunConnect(unittest.TestCase):
    def supervisor(self, found, name="Seestar S50"):
        self.connect = MagicMock(return_value=True)
        self.persist = MagicMock()
        return NodeSupervisor(
            load_config=lambda: {}, devices_connected=lambda: False,
            connect_default=self.connect, watcher_ok=lambda: True,
            restart_watcher=lambda: True, discover_servers=lambda: found,
            persist_default_server=self.persist,
            fetch_identity=lambda h, p: {"device_name": name})

    def test_no_telescope(self):
        s = self.supervisor([])
        s._check_device_connection(1.0)
        self.connect.assert_not_called()

    def test_one_telescope_is_offered_not_connected(self):
        """It could be a neighbour's; only the member's choice is saved."""
        s = self.supervisor([SCOPE])
        s._check_device_connection(1.0)
        self.connect.assert_not_called()
        self.persist.assert_not_called()
        self.assertEqual(len(s.found), 1)

    def test_several_are_left_for_the_member(self):
        s = self.supervisor([SCOPE, dict(SCOPE, address="192.168.1.10")])
        s._check_device_connection(1.0)
        self.connect.assert_not_called()
        self.assertEqual(len(s.found), 2)

    def test_something_that_is_not_a_telescope_is_not_touched(self):
        s = self.supervisor([dict(SCOPE, device_name="Simulator")], name="Simulator")
        s._check_device_connection(1.0)
        self.connect.assert_not_called()


class LinkEndpoint(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.node = MagicMock()
        self.node._config = {}
        self.node.credentials.return_value = ("node_a", "key")
        self.result = (guest_link.LINKED, "ok")
        app = Flask(__name__)

        def link(client, node_id, api_key, **kw):
            self.calls.append(("cloud", kw["latitude"], kw["longitude"]))
            return self.result

        setup_assistant.register(
            app, telescope_state=lambda: {"connected": False, "found": []},
            load_config=lambda: {}, cloud=lambda: self.node,
            set_observer=lambda *a: None,
            client_factory=lambda: MagicMock(base="https://x.invalid"),
            save_location=lambda lat, lon: self.calls.append(("local", lat, lon)),
            link=link)
        self.http = app.test_client()

    def post(self, **body):
        return self.http.post("/api/setup/link", json=body)

    def test_bad_location_changes_nothing(self):
        for body in ({}, {"latitude": 0, "longitude": 0}, {"latitude": 91, "longitude": 1}):
            self.assertEqual(self.post(**body).status_code, 400)
        self.assertEqual(self.calls, [])

    def test_local_location_is_saved_before_the_cloud_hears_it(self):
        """Otherwise the node thinks it moved and slews for a horizon scan."""
        self.assertTrue(self.post(latitude="40.7", longitude="-74").get_json()["ok"])
        self.assertEqual(self.calls, [("local", 40.7, -74.0), ("cloud", 40.7, -74.0)])

    def test_failure_is_reported(self):
        self.result = (guest_link.FAILED, "offline")
        resp = self.post(latitude=40, longitude=-74)
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["detail"], "offline")

    def test_already_owned_still_lets_setup_finish(self):
        self.result = (guest_link.OWNED, "x")
        self.assertTrue(self.post(latitude=40, longitude=-74).get_json()["owned"])


class StatusEndpoint(unittest.TestCase):
    def status(self, claude, chatgpt):
        from unittest.mock import patch
        app = Flask(__name__)
        setup_assistant.register(
            app, telescope_state=lambda: {"connected": False, "found": []},
            load_config=lambda: {}, cloud=lambda: None, set_observer=lambda *a: None,
            client_factory=lambda: MagicMock(base="https://x.invalid"))
        with patch.object(setup_assistant, "installed_clients",
                          return_value=["Claude Desktop"] if claude else []), \
             patch.object(setup_assistant.codex_config, "present", return_value=chatgpt), \
             patch.object(setup_assistant.session_store, "load", return_value=None):
            return app.test_client().get("/api/setup/status").get_json()

    def test_each_assistant_is_detected_on_its_own(self):
        self.assertEqual(self.status(True, False)["assistants"],
                         {"claude": True, "chatgpt": False})
        self.assertEqual(self.status(False, True)["assistants"],
                         {"claude": False, "chatgpt": True})

    def test_neither_and_both(self):
        none = self.status(False, False)
        self.assertEqual(none["assistants"], {"claude": False, "chatgpt": False})
        self.assertFalse(none["claude_installed"])
        both = self.status(True, True)
        self.assertTrue(both["claude_installed"])


class GuestLink(unittest.TestCase):
    def run_link(self, status, payload=None):
        client = MagicMock(base="https://x.invalid")
        resp = MagicMock(status_code=status, ok=status < 400)
        resp.json.return_value = payload or {}
        result = guest_link.link_guest(client, "n", "k", post=lambda *a, **k: resp)
        return result[0], client

    def test_token_is_saved_and_not_returned(self):
        status, client = self.run_link(200, {"token": "secret"})
        self.assertEqual(status, guest_link.LINKED)
        client.set_token.assert_called_once_with("secret")

    def test_owned_and_failed(self):
        self.assertEqual(self.run_link(409)[0], guest_link.OWNED)
        self.assertEqual(self.run_link(500)[0], guest_link.FAILED)


if __name__ == "__main__":
    unittest.main()


class SetupStateAndErrorTests(unittest.TestCase):
    """A saved telescope that failed to connect must be retryable from the setup page."""

    def test_setup_state_reports_the_port_to_retry(self):
        import src.dashboard as dash
        with dash._state_lock:
            dash._state["server"] = {"address": "172.22.6.32", "port": 32323}
        state = dash._setup_state()
        self.assertEqual(state["address"], "172.22.6.32")
        self.assertEqual(state["port"], 32323)

    def test_unreachable_message_points_at_retry_not_only_the_router(self):
        import src.dashboard as dash
        msg = dash._friendly_conn_error(
            "telescope", "172.22.6.32", 32323, ConnectionError("timed out"))
        self.assertIn("Try again", msg)
        self.assertIn("retrying on its own", msg)

    def test_setup_state_falls_back_to_saved_server_after_failed_connect(self):
        from unittest.mock import patch
        import src.dashboard as dash
        with dash._state_lock:
            dash._state["server"] = None  # what _do_connect leaves after a failure
        cfg = {"alpaca": {"default_server": {"address": "172.22.6.32", "port": 32323}}}
        with patch.object(dash, "_load_config", return_value=cfg):
            state = dash._setup_state()
        self.assertEqual(state["address"], "172.22.6.32")
        self.assertEqual(state["port"], 32323)
