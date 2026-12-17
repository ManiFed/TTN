"""Issue #204: a blank Seestar serial must not leave a stale name or veto reconnect."""

import copy
import unittest
from unittest.mock import MagicMock, patch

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

    def test_exact_serial_preferred_over_blank_serial(self):
        blank = {"address": "10.0.0.3", "port": 32323,
                 "device_name": "Seestar S50", "serial": ""}
        exact = _entry("Seestar S50", "mine")
        connect = MagicMock(side_effect=lambda h, p: h != "10.0.0.1")
        _supervisor([blank, exact], "mine", connect)._check_device_connection(1.0)
        hosts = [c.args[0] for c in connect.call_args_list]
        self.assertEqual(hosts[1], "10.0.0.2")
        self.assertNotIn("10.0.0.3", hosts)

    def test_ambiguous_blank_serials_rejected(self):
        a = _entry("Seestar S50")
        b = {"address": "10.0.0.3", "port": 32323,
             "device_name": "Seestar S50", "serial": ""}
        connect = MagicMock(return_value=False)
        _supervisor([a, b], "mine", connect)._check_device_connection(1.0)
        hosts = [c.args[0] for c in connect.call_args_list]
        self.assertNotIn("10.0.0.2", hosts)
        self.assertNotIn("10.0.0.3", hosts)


class StaleNameOnConnect(unittest.TestCase):
    def test_name_saved_and_serial_preserved_when_serial_blank(self):
        import src.dashboard as dash
        saved_state = copy.deepcopy(dash._state)
        # Cleanups run last-in first-out: clear, then restore.
        self.addCleanup(dash._state.update, saved_state)
        self.addCleanup(dash._state.clear)
        cfg = {"alpaca": {"api_version": 1},
               "devices": {"telescope": {"enabled": True, "device_number": 0}}}
        patches = []
        with patch.object(dash, "_load_config", return_value=cfg), \
             patch.object(dash, "Telescope", return_value=MagicMock()), \
             patch.object(dash, "_safety_mgr", None), \
             patch.object(dash, "_sync_mount_site_time"), \
             patch.object(dash, "_cloud", None), \
             patch.object(dash, "_start_poller") as start_poller, \
             patch.object(dash, "_auto_mount_and_watch"), \
             patch("alpaca.discovery._fetch_device_info",
                   return_value={"device_name": "Seestar S50", "serial": ""}), \
             patch("src.config_patch.apply_config_patch") as apply, \
             patch.object(dash, "_tel", None), patch.object(dash, "_cam", None), \
             patch.object(dash, "_foc", None), patch.object(dash, "_cover", None):
            _body, status = dash._do_connect("10.0.0.9", 32323)
        self.assertEqual(status, 200)
        start_poller.assert_called_once_with()
        apply.assert_called_once_with(
            {"observatory": {"telescope_name": "Seestar S50"}})


if __name__ == "__main__":
    unittest.main()


class PinnedDefaultServer(unittest.TestCase):
    def test_pinned_server_never_rediscovers(self):
        discover = MagicMock(return_value=[_entry("Seestar S50", "mine")])
        connect = MagicMock(return_value=False)
        cfg = {"alpaca": {"default_server": {"address": "10.0.0.1", "port": 32323},
                          "pin_default_server": True},
               "observatory": {"telescope_serial": "mine"}}
        s = NodeSupervisor(
            load_config=lambda: cfg, devices_connected=lambda: False,
            connect_default=connect, watcher_ok=lambda: True,
            restart_watcher=lambda: True, discover_servers=discover,
            persist_default_server=MagicMock(),
            fetch_identity=lambda h, p: {"device_name": "Seestar S50"})
        s._check_device_connection(1.0)
        discover.assert_not_called()
        self.assertEqual([c.args for c in connect.call_args_list],
                         [("10.0.0.1", 32323)])

    def test_pinned_server_identity_reject_does_not_rescan(self):
        discover = MagicMock(return_value=[_entry("Seestar S50", "mine")])
        connect = MagicMock(return_value=True)
        cfg = {"alpaca": {"default_server": {"address": "10.0.0.1", "port": 32323},
                          "pin_default_server": True}}
        s = NodeSupervisor(
            load_config=lambda: cfg, devices_connected=lambda: False,
            connect_default=connect, watcher_ok=lambda: True,
            restart_watcher=lambda: True, discover_servers=discover,
            fetch_identity=lambda h, p: {"device_name": "N.I.N.A."})
        s._check_device_connection(1.0)
        discover.assert_not_called()
        self.assertEqual(connect.call_count, 1)

    def test_unpinned_server_still_rediscovers(self):
        connect = MagicMock(side_effect=lambda h, p: h == "10.0.0.2")
        _supervisor([_entry("Seestar S50", "mine")], "mine",
                    connect)._check_device_connection(1.0)
        connect.assert_any_call("10.0.0.2", 32323)
