"""
ALPACA Autodiscovery (ASCOM standard, section 3).

Sends the UDP broadcast "alpacadiscovery1" and collects JSON responses
from any ALPACA servers on the LAN. Each response contains an 'AlpacaPort'
field giving the HTTP port the server listens on.
"""

import concurrent.futures
import json
import ipaddress
import time
import logging
import socket

import requests

logger = logging.getLogger(__name__)

DISCOVERY_MESSAGE = b"alpacadiscovery1"
BROADCAST_ADDR = "255.255.255.255"

# Some shared networks (apartment Wi-Fi, guest Wi-Fi, hotspots) drop UDP
# broadcasts between clients. Direct TCP still works there, so when the
# broadcast gets no answer we can sweep the local /24 for ALPACA servers.
# 32323 is the Seestar's on-device ALPACA port; 11111 is the ASCOM default.
SWEEP_PORTS = (32323, 11111)
_SWEEP_CONNECT_TIMEOUT = 0.25
_SWEEP_WORKERS = 64


def _local_ipv4_addresses() -> list[str]:
    """Return this host's private IPv4 address for the default route."""
    addrs = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # connect() on UDP only picks a route; it sends no packets.
            sock.connect(("8.8.8.8", 80))
            ip = ipaddress.ip_address(sock.getsockname()[0])
            if ip.version == 4 and ip.is_private:
                addrs.append(str(ip))
    except Exception:
        pass
    return addrs


def _broadcast_targets() -> list[str]:
    """Directed broadcast address of each local /24, plus limited broadcast."""
    targets = [BROADCAST_ADDR]
    for addr in _local_ipv4_addresses():
        try:
            net = ipaddress.ip_network(f"{addr}/24", strict=False)
        except ValueError:
            continue
        bcast = str(net.broadcast_address)
        if bcast not in targets:
            targets.append(bcast)
    return targets


def _tcp_port_open(address: str, port: int, timeout: float = _SWEEP_CONNECT_TIMEOUT) -> bool:
    """True when a TCP connection to address:port opens within timeout."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((address, port)) == 0
    except OSError:
        return False


def _sweep_local_subnets(seen: set, ports=SWEEP_PORTS) -> list[dict]:
    """Find ALPACA servers on the local /24 without relying on UDP broadcast."""
    local = _local_ipv4_addresses()
    if not local:
        return []
    hosts = []
    for addr in local:
        try:
            net = ipaddress.ip_network(f"{addr}/24", strict=False)
        except ValueError:
            continue
        for host in net.hosts():
            ip = str(host)
            if ip != addr:
                hosts.append(ip)
    targets = [(ip, int(port)) for ip in hosts for port in ports]
    open_endpoints = []
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=_SWEEP_WORKERS) as ex:
            results = ex.map(lambda hp: (hp, _tcp_port_open(*hp)), targets)
            open_endpoints = [hp for hp, is_open in results if is_open]
    found = []
    for address, port in open_endpoints:
        endpoint = (address, port)
        if endpoint in seen:
            continue
        seen.add(endpoint)
        info = _fetch_device_info(address, port)
        if info:
            found.append({"address": address, "port": port, "source": "sweep", **info})
            logger.info(
                "ALPACA server at %s:%d found by subnet sweep (broadcast got no reply)",
                address, port,
            )
    return found

# A Starfront-night LAN is full of ALPACA decoys that will happily answer the
# discovery broadcast and accept a connection: N.I.N.A.'s built-in Alpaca
# server (commonly on :32330) and the ASCOM/Alpaca simulator (commonly on
# :32323). Reconnecting to either wastes a night. Identity is verified from
# the device name/description string returned by the ALPACA management API
# (see _fetch_device_info below) — reject anything that names a simulator or
# NINA, and only accept strings that positively name a ZWO Seestar.
_REJECT_IDENTITY_SUBSTRINGS = (
    "nina",
    "n.i.n.a",
    "ascom simulator",
    "alpaca simulator",
    "simulator",
)
_ACCEPT_IDENTITY_SUBSTRINGS = (
    "seestar",
    "zwo",
    "s50",
    "s30",
)


def is_verified_seestar(device_name: str) -> bool:
    """Return True only when *device_name* positively identifies a real ZWO
    Seestar (S50 / S30PROSF).

    Identity is unknown-by-default: a blank name, a name that doesn't
    mention Seestar/ZWO/S50/S30, or one that names a known decoy (NINA, an
    ASCOM or Alpaca simulator) is rejected. This is deliberately stricter
    than "not a known decoy" — an unrecognized responder on the LAN is not
    assumed to be the telescope just because it isn't obviously a simulator.
    """
    name = (device_name or "").strip().lower()
    if not name:
        return False
    if any(bad in name for bad in _REJECT_IDENTITY_SUBSTRINGS):
        return False
    return any(good in name for good in _ACCEPT_IDENTITY_SUBSTRINGS)



# Issue #298: the Seestar's on-device ALPACA server lists its telescope with a
# blank UniqueID, so discovery and node status reported serial "". The
# Seestar's own control protocol (TCP 4700, newline-delimited JSON-RPC)
# reports the hardware serial as device.sn in get_device_state. It is only
# queried, read-only, for a device whose ALPACA name identifies a Seestar.
SEESTAR_CONTROL_PORT = 4700
_SEESTAR_SERIAL_TIMEOUT = 2.0


def _seestar_serial_from_reply(obj) -> str:
    """Pull device.sn out of a Seestar JSON-RPC reply, if present."""
    if not isinstance(obj, dict):
        return ""
    result = obj.get("result")
    if not isinstance(result, dict):
        return ""
    device = result.get("device")
    candidates = []
    if isinstance(device, dict):
        candidates += [device.get("sn"), device.get("serial")]
    candidates += [result.get("sn")]
    for c in candidates:
        if isinstance(c, (str, int)) and str(c).strip():
            return str(c).strip()
    return ""


def _fetch_seestar_serial(address: str, timeout: float = _SEESTAR_SERIAL_TIMEOUT) -> str:
    """Read-only query of a Seestar's hardware serial over its control port.

    Returns "" on any failure (port closed, timeout, unexpected reply), so
    callers behave exactly as before when the serial cannot be read.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return ""
    if not ip.is_private:
        return ""
    host = str(ip)
    deadline = time.monotonic() + timeout
    buf = b""
    try:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect((host, SEESTAR_CONTROL_PORT))
            for n, method in enumerate(("get_device_state", "get_device_info"), start=1):
                sock.sendall((json.dumps({"id": n, "method": method}) + "\r\n").encode())
                answered = False
                while time.monotonic() < deadline:
                    sock.settimeout(max(0.05, deadline - time.monotonic()))
                    try:
                        chunk = sock.recv(65536)
                    except TimeoutError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    # Replies are newline-delimited; the device also pushes
                    # unsolicited events, so scan every complete line.
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    if not chunk:
                        # Peer closed: a final reply may lack its newline.
                        lines.append(buf)
                        buf = b""
                    # Only complete lines are parsed; the unfinished tail
                    # stays buffered until its newline arrives.
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line.decode("utf-8", "replace"))
                        except (json.JSONDecodeError, ValueError):
                            continue
                        serial = _seestar_serial_from_reply(obj)
                        if serial:
                            return serial
                        if isinstance(obj, dict) and (obj.get("id") == n or obj.get("method") == method
                                or "result" in obj or "code" in obj):
                            answered = True  # this method replied without a serial
                    if answered:
                        break
                    if not chunk or len(buf) > 1_000_000:
                        return ""
    except Exception:
        # Never let a control-protocol failure erase the ALPACA identity.
        return ""
    return ""


def _fetch_device_info(address: str, port: int) -> dict:
    """Query the ALPACA management API for device name and serial (UniqueID)."""
    # Discovery replies are unauthenticated UDP packets.  Do not let a reply
    # turn this LAN-only helper into a request proxy.
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return {}
    if not ip.is_private or not 1 <= port <= 65535:
        return {}
    try:
        host = f"[{ip}]" if ip.version == 6 else str(ip)
        url = f"http://{host}:{port}/management/v1/configureddevices"
        r = requests.get(url, timeout=3)
        r.raise_for_status()
        devices = r.json().get("Value", [])
        for dev in devices:
            if dev.get("DeviceType", "").lower() == "telescope":
                name = dev.get("DeviceName", "")
                serial = str(dev.get("UniqueID") or "").strip()
                if not serial and is_verified_seestar(name):
                    # Issue #298: Seestar ALPACA reports a blank UniqueID;
                    # fall back to the hardware serial from its control port.
                    serial = _fetch_seestar_serial(str(ip))
                return {
                    "device_name": name,
                    "serial": serial,
                }
    except Exception:
        pass
    return {}


def discover_servers(
    port: int = 32227,
    timeout: float = 5.0,
    *,
    configured_server: dict | None = None,
    connected_server: dict | None = None,
    sweep_subnet: bool = False,
) -> list[dict]:
    """
    Broadcast the ALPACA discovery datagram and return a list of discovered
    servers, with a direct management probe for known endpoints that did not
    respond. Each result identifies its source as udp, sweep, connected or
    configured.

    With sweep_subnet=True, a TCP sweep of the local /24 is used as a fallback
    when the UDP broadcast gets no reply (some shared networks block broadcast).
    """
    found = []
    seen = set()

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(timeout)
            # Binding to all interfaces ('') is intentional and required here:
            # this is a UDP broadcast socket (SO_BROADCAST) used to send the
            # ALPACA discovery datagram to 255.255.255.255 and receive replies
            # from any local interface/subnet the LAN telescope may be on.
            # Binding to a single interface would silently miss replies on
            # multi-homed hosts. Port 0 lets the OS pick an ephemeral source
            # port, so this never listens on a well-known/fixed port either.
            sock.bind(("", 0))  # lgtm[py/bind-socket-all-network-interfaces]

            logger.debug("Broadcasting ALPACA discovery on port %d", port)
            for target in _broadcast_targets():
                try:
                    sock.sendto(DISCOVERY_MESSAGE, (target, port))
                except OSError as exc:
                    logger.debug("Broadcast to %s failed: %s", target, exc)

            while True:
                try:
                    data, addr = sock.recvfrom(1024)
                    payload = json.loads(data.decode("utf-8"))
                    alpaca_port = int(payload.get("AlpacaPort", 11111))
                    if not 1 <= alpaca_port <= 65535:
                        continue
                    endpoint = (addr[0], alpaca_port)
                    if endpoint in seen:
                        continue
                    seen.add(endpoint)
                    entry = {"address": addr[0], "port": alpaca_port, "source": "udp"}
                    logger.info("Discovered ALPACA server at %s:%d", entry["address"], entry["port"])
                    found.append(entry)
                except TimeoutError:
                    break
                except (json.JSONDecodeError, ValueError) as exc:
                    logger.warning("Ignoring malformed discovery response from %s: %s", addr[0], exc)
    except OSError as exc:
        logger.error("Discovery socket error: %s", exc)

    udp_found = bool(found)

    for entry in found:
        info = _fetch_device_info(entry["address"], entry["port"])
        entry.update(info)
        if info.get("device_name"):
            logger.info(
                "  → %s (serial: %s)",
                info["device_name"], info.get("serial", "unknown"),
            )

    if sweep_subnet and not udp_found:
        found.extend(_sweep_local_subnets(seen))

    for source, server in (("connected", connected_server), ("configured", configured_server)):
        if not isinstance(server, dict):
            continue
        try:
            address = str(ipaddress.ip_address(server.get("address")))
            alpaca_port = int(server.get("port", 11111))
        except (TypeError, ValueError, OverflowError):
            continue
        endpoint = (address, alpaca_port)
        if endpoint in seen:
            continue
        seen.add(endpoint)
        info = _fetch_device_info(address, alpaca_port)
        if info:
            found.append({"address": address, "port": alpaca_port, "source": source, **info})
            logger.info("ALPACA server at %s:%d reachable via %s endpoint without UDP reply",
                        address, alpaca_port, source)

    if not found:
        logger.warning("No ALPACA servers found within %.1f s", timeout)
    return found
