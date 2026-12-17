"""Identity verification for ALPACA discovery (issue #97).

A Starfront-night LAN answers the discovery broadcast with real hardware
mixed in among decoys: N.I.N.A.'s built-in Alpaca server (:32330) and the
ASCOM/Alpaca simulator (:32323). ``is_verified_seestar`` is the gate that
keeps a reconnect from ever treating one of those as the telescope.
"""

import unittest
from unittest.mock import call, patch

from alpaca.discovery import discover_servers, is_verified_seestar


class IsVerifiedSeestarTest(unittest.TestCase):
    def test_accepts_seestar_s50(self):
        self.assertTrue(is_verified_seestar("Seestar S50 Telescope"))

    def test_accepts_seestar_s30prosf(self):
        self.assertTrue(is_verified_seestar("Seestar S30PROSF Telescope"))

    def test_accepts_zwo_branded_name(self):
        self.assertTrue(is_verified_seestar("ZWO Seestar Alpaca Driver"))

    def test_accepts_case_insensitively(self):
        self.assertTrue(is_verified_seestar("SEESTAR S50"))

    def test_rejects_nina(self):
        self.assertFalse(is_verified_seestar("N.I.N.A. Telescope Simulator"))
        self.assertFalse(is_verified_seestar("NINA Alpaca Device"))

    def test_rejects_ascom_simulator(self):
        self.assertFalse(is_verified_seestar("ASCOM Simulator Telescope"))

    def test_rejects_alpaca_simulator(self):
        self.assertFalse(is_verified_seestar("Alpaca Simulator"))

    def test_rejects_generic_simulator(self):
        self.assertFalse(is_verified_seestar("Telescope Simulator"))

    def test_rejects_blank_or_unknown_name(self):
        self.assertFalse(is_verified_seestar(""))
        self.assertFalse(is_verified_seestar(None))
        self.assertFalse(is_verified_seestar("Some Other Mount"))

    def test_nina_naming_seestar_is_still_rejected(self):
        # Belt and suspenders: a decoy that happens to mention "seestar" in
        # its string but is clearly NINA must still be rejected -- reject
        # patterns take priority over accept patterns.
        self.assertFalse(is_verified_seestar("N.I.N.A. (Seestar profile)"))


class DiscoverKnownServersTest(unittest.TestCase):
    @patch("alpaca.discovery._fetch_device_info")
    @patch("alpaca.discovery.socket.socket")
    def test_connected_server_is_returned_without_udp_reply(self, socket, fetch_info):
        socket.return_value.__enter__.return_value.recvfrom.side_effect = TimeoutError
        fetch_info.return_value = {"device_name": "Seestar S50", "serial": "S50-1"}
        server = {"address": "192.168.1.10", "port": 32323}

        self.assertEqual(discover_servers(configured_server=server, connected_server=server), [
            {**server, "source": "connected", **fetch_info.return_value},
        ])
        fetch_info.assert_called_once_with("192.168.1.10", 32323)

    @patch("alpaca.discovery._fetch_device_info")
    @patch("alpaca.discovery.socket.socket")
    def test_udp_is_deduplicated_and_configured_probe_is_added(self, socket, fetch_info):
        reply = b'{"AlpacaPort": 32323}', ("192.168.1.10", 32227)
        socket.return_value.__enter__.return_value.recvfrom.side_effect = [reply, reply, TimeoutError]
        fetch_info.side_effect = [{}, {"device_name": "Seestar S50", "serial": ""}]
        configured = {"address": "192.168.1.11", "port": 32323}

        self.assertEqual(discover_servers(
            connected_server={"address": "192.168.1.10", "port": "32323"},
            configured_server=configured,
        ), [
            {"address": "192.168.1.10", "port": 32323, "source": "udp"},
            {**configured, "source": "configured", "device_name": "Seestar S50", "serial": ""},
        ])
        self.assertEqual(fetch_info.call_args_list, [
            call("192.168.1.10", 32323), call("192.168.1.11", 32323),
        ])

    @patch("alpaca.discovery._fetch_device_info", return_value={})
    @patch("alpaca.discovery.socket.socket", side_effect=OSError)
    def test_unreachable_configured_endpoint_is_not_reported(self, socket, fetch_info):
        self.assertEqual(discover_servers(
            configured_server={"address": "192.168.1.11", "port": 32323},
        ), [])
        fetch_info.assert_called_once_with("192.168.1.11", 32323)


if __name__ == "__main__":
    unittest.main()
