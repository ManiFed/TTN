"""Issue #298: node status / discovery reported a blank serial for a connected
Seestar whose on-device ALPACA server lists the telescope with UniqueID "".

The hardware serial is read from the Seestar control protocol (TCP 4700,
get_device_state -> result.device.sn) when, and only when, UniqueID is blank
and the ALPACA device name identifies a Seestar.
"""

import copy
import json
import socket
import threading
import unittest
from unittest.mock import MagicMock, patch

from alpaca import discovery
from alpaca.discovery import _fetch_device_info, _fetch_seestar_serial


class _FakeControl:
    """Tiny newline-delimited JSON-RPC server standing in for a Seestar."""

    def __init__(self, replies, push_event=True):
        self.replies = replies
        self.push_event = push_event
        self.methods = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            conn.settimeout(3)
            buf = b""
            try:
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line)
                        self.methods.append(req["method"])
                        if self.push_event:
                            conn.sendall(b'{"Event":"PiStatus","state":{}}\r\n')
                        reply = self.replies.get(req["method"])
                        if reply is not None:
                            conn.sendall((json.dumps(reply) + "\r\n").encode())
            except OSError:
                return

    def close(self):
        self.sock.close()


def _mgmt_response(name, unique_id):
    resp = MagicMock()
    resp.json.return_value = {"Value": [
        {"DeviceType": "Camera", "DeviceName": name, "UniqueID": "cam"},
        {"DeviceType": "Telescope", "DeviceName": name, "UniqueID": unique_id},
    ]}
    return resp


class SeestarSerialFallback(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()

    def server(self, replies, **kw):
        s = _FakeControl(replies, **kw)
        self.servers.append(s)
        p = patch.object(discovery, "SEESTAR_CONTROL_PORT", s.port)
        p.start()
        self.addCleanup(p.stop)
        return s

    def test_reads_sn_from_get_device_state(self):
        self.server({"get_device_state": {
            "method": "get_device_state",
            "result": {"device": {"name": "Seestar", "sn": "SN-ABC123"}}}})
        self.assertEqual(_fetch_seestar_serial("127.0.0.1"), "SN-ABC123")

    def test_falls_back_to_get_device_info(self):
        srv = self.server({
            "get_device_state": {"result": {"device": {}}},
            "get_device_info": {"result": {"sn": "SN-INFO"}},
        })
        self.assertEqual(_fetch_seestar_serial("127.0.0.1"), "SN-INFO")
        self.assertIn("get_device_info", srv.methods)

    def test_reply_split_before_its_newline_does_not_break_fallback(self):
        # Review on #303: a reply delivered without its trailing newline must
        # not be re-parsed later and mistaken for the next method's answer.
        chunks = [b'{"id":1,"result":{"device":{}}}', b'\r\n',
                  b'{"id":2,"result":{"device":{"sn":"SN-SPLIT"}}}\r\n']
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.side_effect = chunks + [b""] * 10
        with patch.object(discovery.socket, "socket", return_value=sock):
            self.assertEqual(_fetch_seestar_serial("127.0.0.1"), "SN-SPLIT")

    def test_closed_port_returns_blank(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with patch.object(discovery, "SEESTAR_CONTROL_PORT", port):
            self.assertEqual(_fetch_seestar_serial("127.0.0.1", timeout=0.5), "")

    def test_silent_server_times_out_blank(self):
        self.server({})
        self.assertEqual(_fetch_seestar_serial("127.0.0.1", timeout=0.4), "")

    def test_public_or_invalid_address_never_queried(self):
        with patch.object(discovery.socket, "socket") as sock:
            self.assertEqual(_fetch_seestar_serial("8.8.8.8"), "")
            self.assertEqual(_fetch_seestar_serial("not-an-ip"), "")
            sock.assert_not_called()

    @patch("alpaca.discovery.requests.get")
    def test_blank_uniqueid_seestar_gets_hardware_serial(self, get):
        get.return_value = _mgmt_response("Seestar Alpaca Telescope", "")
        self.server({"get_device_state": {"result": {"device": {"sn": "SN-298"}}}})
        self.assertEqual(_fetch_device_info("127.0.0.1", 32323),
                         {"device_name": "Seestar Alpaca Telescope", "serial": "SN-298"})

    @patch("alpaca.discovery.requests.get")
    def test_reported_uniqueid_is_kept_and_control_port_not_queried(self, get):
        get.return_value = _mgmt_response("Seestar S50", "UID-1")
        with patch("alpaca.discovery._fetch_seestar_serial") as native:
            info = _fetch_device_info("127.0.0.1", 32323)
        self.assertEqual(info["serial"], "UID-1")
        native.assert_not_called()

    @patch("alpaca.discovery.requests.get")
    def test_non_seestar_with_blank_uniqueid_not_queried(self, get):
        for name in ("Alpaca Telescope Sim", "N.I.N.A. Telescope", "Generic Mount"):
            get.return_value = _mgmt_response(name, "")
            with patch("alpaca.discovery._fetch_seestar_serial") as native:
                info = _fetch_device_info("127.0.0.1", 32323)
            self.assertEqual(info, {"device_name": name, "serial": ""})
            native.assert_not_called()

    @patch("alpaca.discovery.requests.get")
    def test_unreachable_control_port_keeps_previous_blank_behaviour(self, get):
        get.return_value = _mgmt_response("Seestar Alpaca Telescope", "")
        with patch("alpaca.discovery._fetch_seestar_serial", return_value=""):
            info = _fetch_device_info("127.0.0.1", 32323)
        self.assertEqual(info["serial"], "")


class StatusShowsSerial(unittest.TestCase):
    def test_connect_puts_hardware_serial_in_status(self):
        import src.dashboard as dash
        saved_state = copy.deepcopy(dash._state)
        self.addCleanup(dash._state.update, saved_state)
        self.addCleanup(dash._state.clear)
        cfg = {"alpaca": {"api_version": 1},
               "devices": {"telescope": {"enabled": True, "device_number": 0}}}
        with patch.object(dash, "_load_config", return_value=cfg), \
             patch.object(dash, "Telescope", return_value=MagicMock()), \
             patch.object(dash, "_safety_mgr", None), \
             patch.object(dash, "_sync_mount_site_time"), \
             patch.object(dash, "_cloud", None), \
             patch.object(dash, "_start_poller"), \
             patch.object(dash, "_auto_mount_and_watch"), \
             patch("alpaca.discovery.requests.get",
                   return_value=_mgmt_response("Seestar Alpaca Telescope", "")), \
             patch("alpaca.discovery._fetch_seestar_serial", return_value="SN-298"), \
             patch.object(dash, "_connect_optional", return_value=None), \
             patch("src.config_patch.apply_config_patch") as apply, \
             patch.object(dash, "_tel", None), patch.object(dash, "_cam", None), \
             patch.object(dash, "_foc", None), patch.object(dash, "_cover", None):
            _body, status = dash._do_connect("172.22.6.32", 32323)
            snap = dash.app.test_client().get("/api/status").get_json()
        self.assertEqual(status, 200)
        self.assertEqual(snap["telescope"]["serial"], "SN-298")
        apply.assert_called_once_with({"observatory": {
            "telescope_serial": "SN-298",
            "telescope_name": "Seestar Alpaca Telescope"}})


if __name__ == "__main__":
    unittest.main()
