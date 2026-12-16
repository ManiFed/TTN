"""Seestar native control (TCP 4700, newline-delimited JSON-RPC).

The Seestar's ALPACA driver on older firmware answers Park with error 1024
"not implemented" (issue #203), so the safety stop could only switch
tracking off and the mount stayed out, arm open. The Seestar's own control
protocol has a real park: ``scope_park`` folds the arm closed and reports
completion as a ``ScopeHome`` event, and ``get_device_state`` then shows
``mount.close: true``.

Method names and the completion signal follow the community references:
smart-underworld/seestar_alp (device/seestar_device.py, simulator,
emulator/stubs/stub_mount.c) and irjudson/seestar-api.
Manual clock recovery uses the same ``pi_set_time`` command as Seestar startup.

Firmware 7.18+ requires a signed challenge (``get_verify_str`` then
``verify_client``) before it accepts commands. This module never ships a
key: an operator may point ``seestar.rpc_key_path`` at their own PEM key.
Without one, or on firmware that switches the session to its encrypted RPC
layer, the park fails with a clear :class:``SeestarRpcError`` instead of a
fake success. ZWO's own ALPACA driver implements Park from v1.1.2-1, which
needs none of this.

Only private (LAN) addresses are contacted.
"""

from __future__ import annotations

import base64
import ipaddress
import itertools
import json
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SEESTAR_CONTROL_PORT = 4700

# Seestar JSON-RPC "method not found" / unsupported command.
RPC_METHOD_NOT_FOUND = 103

_PARK_TIMEOUT_S = 120.0
_POLL_INTERVAL_S = 2.0
_CONNECT_TIMEOUT_S = 5.0
_REPLY_TIMEOUT_S = 10.0


class SeestarRpcError(RuntimeError):
    """The native park could not be done; the message says why."""


class SeestarRpcUnsupported(SeestarRpcError):
    """This firmware does not offer the requested native method."""


class SeestarRpcAuthRequired(SeestarRpcError):
    """Firmware 7.18+ wants a signed challenge and no key is configured."""


def _private_host(host: str) -> str:
    try:
        ip = ipaddress.ip_address(str(host).strip())
    except ValueError as exc:
        raise SeestarRpcError(
            f"native Seestar control needs a LAN IP address, got {host!r}"
        ) from exc
    if not ip.is_private or ip.is_loopback or ip.is_unspecified:
        raise SeestarRpcError(
            f"refusing native Seestar control of non-LAN address {host}"
        )
    return str(ip)


def _sign_challenge(challenge: str, key_path: str) -> str:
    """SHA-1 / PKCS#1 v1.5 signature of the challenge, base64 encoded."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as exc:  # pragma: no cover - cryptography is required
        raise SeestarRpcError("the cryptography package is not installed") from exc
    try:
        with open(key_path, "rb") as fh:
            key = serialization.load_pem_private_key(fh.read(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise SeestarRpcAuthRequired(
            f"could not load the Seestar control key at {key_path}: {exc}"
        ) from exc
    sig = key.sign(challenge.encode("utf-8"), padding.PKCS1v15(), hashes.SHA1())
    return base64.b64encode(sig).decode("ascii")


class SeestarRpcClient:
    """One short-lived native control session with a Seestar."""

    def __init__(self, host: str, port: int = SEESTAR_CONTROL_PORT, *,
                 key_path: Optional[str] = None,
                 connect_timeout: float = _CONNECT_TIMEOUT_S,
                 reply_timeout: float = _REPLY_TIMEOUT_S,
                 socket_factory: Callable[..., Any] = socket.create_connection,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self._host = _private_host(host)
        self._port = int(port)
        self._key_path = key_path or None
        self._connect_timeout = connect_timeout
        self._reply_timeout = reply_timeout
        self._socket_factory = socket_factory
        self._clock = clock
        self._sleep = sleep
        self._sock: Any = None
        self._buf = b""
        self._ids = itertools.count(1000)
        self.events: list = []

    # ── session ──────────────────────────────────────────────────────────

    def __enter__(self) -> "SeestarRpcClient":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        try:
            self._sock = self._socket_factory(
                (self._host, self._port), timeout=self._connect_timeout)
        except OSError as exc:
            raise SeestarRpcError(
                f"cannot reach the Seestar control port {self._host}:{self._port}: {exc}"
            ) from exc
        try:
            self._handshake()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _handshake(self) -> None:
        """Authenticate when the firmware asks for it (7.18+)."""
        reply = self.call("get_verify_str", check=False)
        if reply.get("code") == RPC_METHOD_NOT_FOUND:
            return  # pre-7.18 firmware: no authentication
        result = reply.get("result")
        challenge = result.get("str") if isinstance(result, dict) else None
        if not challenge:
            if reply.get("code", 0) not in (0, None):
                raise SeestarRpcError(
                    f"Seestar refused the control handshake: {self._describe(reply)}")
            return
        if not self._key_path:
            raise SeestarRpcAuthRequired(
                "this Seestar firmware (7.18+) only accepts authenticated native "
                "control and no seestar.rpc_key_path is configured; update the "
                "Seestar ALPACA driver to v1.1.2-1 or later for a real Park")
        signed = _sign_challenge(str(challenge), self._key_path)
        verify = self.call("verify_client",
                           {"sign": signed, "data": challenge}, check=False)
        vres = verify.get("result")
        if isinstance(vres, dict) and "key_envelope" in vres:
            raise SeestarRpcUnsupported(
                "this Seestar firmware moves native control to an encrypted "
                "session, which TTN does not speak; update the Seestar ALPACA "
                "driver to v1.1.2-1 or later for a real Park")
        if verify.get("code", 0) not in (0, None) or vres not in (0, None):
            raise SeestarRpcAuthRequired(
                f"Seestar rejected the control key: {self._describe(verify)}")

    # ── JSON-RPC ─────────────────────────────────────────────────────────

    @staticmethod
    def _describe(reply: dict) -> str:
        err = reply.get("error")
        code = reply.get("code")
        return f"code {code}" + (f" ({err})" if err else "")

    def call(self, method: str, params: Any = None, *, check: bool = True,
             timeout: Optional[float] = None) -> dict:
        """Send one command and return its reply; events are kept aside."""
        if self._sock is None:
            raise SeestarRpcError("native Seestar session is not open")
        cmd_id = next(self._ids)
        msg: dict = {"id": cmd_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._sock.sendall((json.dumps(msg) + "\r\n").encode("utf-8"))
        except OSError as exc:
            raise SeestarRpcError(f"Seestar control link failed: {exc}") from exc
        deadline = self._clock() + (self._reply_timeout if timeout is None else timeout)
        while True:
            reply = None
            # Keep the whole batch: one recv() can carry the reply and the
            # event that follows it (e.g. a ScopeHome failure after the
            # scope_park acknowledgement).
            for obj in self._read_lines(deadline):
                if reply is None and obj.get("id") == cmd_id:
                    reply = obj
                elif "Event" in obj:
                    self.events.append(obj)
            if reply is not None:
                if check:
                    self._check(method, reply)
                return reply
            if self._clock() >= deadline:
                raise SeestarRpcError(f"Seestar did not answer {method} in time")

    def _check(self, method: str, reply: dict) -> None:
        code = reply.get("code", 0)
        if code == RPC_METHOD_NOT_FOUND:
            raise SeestarRpcUnsupported(
                f"this Seestar firmware has no {method} command")
        if code not in (0, None):
            raise SeestarRpcError(f"Seestar refused {method}: {self._describe(reply)}")

    def _read_lines(self, deadline: float) -> list:
        remaining = deadline - self._clock()
        if remaining <= 0:
            return []
        try:
            self._sock.settimeout(max(0.05, remaining))
            chunk = self._sock.recv(65536)
        except (socket.timeout, TimeoutError):
            return []
        except OSError as exc:
            raise SeestarRpcError(f"Seestar control link failed: {exc}") from exc
        if not chunk:
            raise SeestarRpcError("Seestar closed the control connection")
        self._buf += chunk
        lines = self._buf.split(b"\n")
        self._buf = lines.pop()
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out

    # ── mount ────────────────────────────────────────────────────────────

    def set_utc_time(self) -> None:
        """Send the calendar fields used by the Seestar startup sequence."""
        now = datetime.now(timezone.utc)
        self.call("pi_set_time", {
            "year": now.year, "mon": now.month, "day": now.day,
            "hour": now.hour, "min": now.minute, "sec": now.second,
            "time_zone": "UTC",
        })

    def arm_closed(self) -> Optional[bool]:
        """``mount.close`` from get_device_state, or None if not reported."""
        reply = self.call("get_device_state")
        result = reply.get("result")
        mount = result.get("mount") if isinstance(result, dict) else None
        close = mount.get("close") if isinstance(mount, dict) else None
        return close if isinstance(close, bool) else None

    def _pop_event(self, name: str) -> Optional[dict]:
        found = None
        keep = []
        for ev in self.events:
            if ev.get("Event") == name:
                found = ev
            else:
                keep.append(ev)
        self.events = keep
        return found

    def _wait_mount(self, event_name: str, want_closed: bool,
                    timeout: float) -> None:
        deadline = self._clock() + timeout
        while True:
            ev = self._pop_event(event_name)
            state = str(ev.get("state", "")).lower() if ev else ""
            if state in ("fail", "failed", "cancel", "cancelled"):
                raise SeestarRpcError(
                    f"Seestar reported {event_name} {state}"
                    + (f": {ev.get('error')}" if ev and ev.get("error") else ""))
            closed = self.arm_closed()
            if closed is want_closed:
                return
            if self._clock() >= deadline:
                raise SeestarRpcError(
                    f"Seestar did not finish {event_name} within {timeout:.0f}s "
                    f"(mount.close={closed})")
            self._sleep(_POLL_INTERVAL_S)

    def park(self, timeout: float = _PARK_TIMEOUT_S) -> None:
        """Fold the arm closed and return once the mount confirms it."""
        self.call("scope_park")
        self._wait_mount("ScopeHome", True, timeout)

    def move_to_horizon(self, timeout: float = _PARK_TIMEOUT_S) -> None:
        """Open the arm to the horizon (the native unpark)."""
        self.call("scope_move_to_horizon")
        self._wait_mount("ScopeMoveToHorizon", False, timeout)


class SeestarNativeMount:
    """Opens a fresh native session per operation."""

    def __init__(self, host: str, port: int = SEESTAR_CONTROL_PORT, *,
                 key_path: Optional[str] = None,
                 timeout: float = _PARK_TIMEOUT_S,
                 client_factory: Callable[..., SeestarRpcClient] = SeestarRpcClient):
        self.host = _private_host(host)
        self.port = int(port)
        self._key_path = key_path or None
        self._timeout = float(timeout)
        self._client_factory = client_factory

    def _session(self) -> SeestarRpcClient:
        return self._client_factory(self.host, self.port, key_path=self._key_path)

    def park(self) -> None:
        with self._session() as rpc:
            rpc.park(timeout=self._timeout)

    def unpark(self) -> None:
        with self._session() as rpc:
            rpc.move_to_horizon(timeout=self._timeout)

    def set_utc_time(self) -> None:
        with self._session() as rpc:
            rpc.set_utc_time()
