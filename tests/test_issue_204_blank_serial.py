"""Issue #204: a blank Seestar serial must not leave a stale name or veto reconnect."""

import unittest
from unittest.mock import MagicMock

from src.node_supervisor import NodeSupervisor


def _supervisor(found, saved_serial, connect):
    cfg = {"alpaca": {"default_server": {"address": "10.0.0.1", "port": 32323}},
           "observatory": {"telescope_serial": saved_serial}}
    return NodeSupervisor(
        load_config=lambda: cfg, devices_connected=lambda: False,
        connect_default=connect, watcher_ok=lambda: True,
        restart_watcher=lambda: True, discover_servers=lambda: found,
        persist_default_server=MagicMock(),
        fetch_identity=lambda h, p: {"device_name": "Seestar S50"})


def _entry(name, serial=""):
    return {"address": "10.0.0.2", "port": 32323,
            "device_name": name, "serial": serial}


class BlankSerialReconnect(unittest.TestCase):
    def run_once(self, entry, saved="OTHER-UNIT"):
        # Saved server fails; only the discovered one can succeed.
        connect = MagicMock(side_effect=lambda h, p: h == "10.0.0.2")
        s = _supervisor([entry], saved, connect)
        s._check_device_connection(1.0)
        return connect

    def test_blank_serial_not_vetoed_by_saved_serial(self):
        connect = self.run_once(_entry("Seestar S50"))
        connect.assert_any_call("10.0.0.2", 32323)

    def test_blank_serial_generic_name_still_rejected(self):
        connect = self.run_once(_entry("Alpaca Telescope"))
        self.assertNotIn(("10.0.0.2", 32323),
                         [c.args for c in connect.call_args_list])

    def test_mismatched_nonblank_serial_still_rejected(self):
        connect = self.run_once(_entry("Seestar S50", "different"))
        self.assertNotIn(("10.0.0.2", 32323),
                         [c.args for c in connect.call_args_list])


if __name__ == "__main__":
    unittest.main()
