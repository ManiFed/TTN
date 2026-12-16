"""Issue #203: a real park for the Seestar through its native control.

Everything here is mocked: no socket is ever opened to a real device.
"""
import base64
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from alpaca.client import AlpacaError, NOT_IMPLEMENTED
from alpaca.seestar_rpc import (
    SeestarNativeMount, SeestarRpcAuthRequired, SeestarRpcClient,
    SeestarRpcError, SeestarRpcUnsupported,
)
from alpaca.telescope import PARK_PARKED, PARK_TRACKING_STOPPED, Telescope


class FakeSeestarSocket:
    """Scripted Seestar control port: answers each JSON-RPC by method."""

    def __init__(self, handlers):
        self.handlers = handlers   # method -> callable(msg) -> list of dicts
        self.sent = []
        self.outbox = []
        self.closed = False
        self.timeouts = []

    def sendall(self, data):
        for line in data.decode().split("\r\n"):
            if not line.strip():
                continue
            msg = json.loads(line)
            self.sent.append(msg)
            handler = self.handlers.get(msg["method"])
            replies = handler(msg) if handler else [
                {"id": msg["id"], "code": 103, "error": "method not found"}]
            for r in replies:
                self.outbox.append((json.dumps(r) + "\r\n").encode())

    def settimeout(self, t):
        self.timeouts.append(t)

    def recv(self, n):
        if not self.outbox:
            raise TimeoutError()
        return self.outbox.pop(0)

    def close(self):
        self.closed = True

    def methods(self):
        return [m["method"] for m in self.sent]


def ok(msg, result=0, **extra):
    r = {"jsonrpc": "2.0", "method": msg["method"], "id": msg["id"],
         "code": 0, "result": result}
    r.update(extra)
    return r


def no_auth(msg):
    return [{"jsonrpc": "2.0", "method": msg["method"], "id": msg["id"],
             "code": 103, "error": "method not found"}]


def device_state(*closed_seq):
    seq = list(closed_seq)

    def handler(msg):
        close = seq.pop(0) if len(seq) > 1 else seq[0]
        return [ok(msg, {"mount": {"close": close, "tracking": False,
                                   "move_type": "none", "equ_mode": False}})]
    return handler


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def client(sock, clock=None, **kw):
    clock = clock or FakeClock()
    factory = MagicMock(return_value=sock)
    c = SeestarRpcClient("192.168.1.50", socket_factory=factory,
                         clock=clock, sleep=clock.sleep, **kw)
    return c, factory


class SeestarRpcParkTests(unittest.TestCase):
    def test_park_waits_until_mount_reports_arm_closed(self):
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth,
            "scope_park": lambda m: [ok(m), {"Event": "ScopeHome", "state": "working"}],
            "get_device_state": device_state(False, False, True),
        })
        c, factory = client(sock)
        with c:
            c.park(timeout=60)
        factory.assert_called_once()
        self.assertEqual(factory.call_args.args[0], ("192.168.1.50", 4700))
        self.assertEqual(sock.methods(), [
            "get_verify_str", "scope_park",
            "get_device_state", "get_device_state", "get_device_state"])
        self.assertTrue(sock.closed)

    def test_events_between_replies_are_skipped(self):
        def park(m):
            return [{"Event": "PiStatus", "temp": 40}, ok(m)]
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth, "scope_park": park,
            "get_device_state": device_state(True)})
        c, _ = client(sock)
        with c:
            c.park()
        self.assertEqual(sock.methods()[-1], "get_device_state")

    def test_firmware_without_scope_park_is_a_clear_error(self):
        sock = FakeSeestarSocket({"get_verify_str": no_auth})
        c, _ = client(sock)
        with c:
            with self.assertRaises(SeestarRpcUnsupported) as cm:
                c.park()
        self.assertIn("scope_park", str(cm.exception))

    def test_scopehome_failure_event_fails_the_park(self):
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth,
            "scope_park": lambda m: [ok(m), {"Event": "ScopeHome", "state": "fail",
                                             "error": "motor stall"}],
            "get_device_state": device_state(False)})
        c, _ = client(sock)
        with c:
            with self.assertRaises(SeestarRpcError) as cm:
                c.park()
        self.assertIn("motor stall", str(cm.exception))

    def test_event_coalesced_with_the_reply_is_not_lost(self):
        """Review #321: a ScopeHome failure in the same read as the ack."""
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth,
            "scope_park": lambda m: [ok(m), {"Event": "ScopeHome", "state": "fail",
                                             "error": "arm blocked"}],
            "get_device_state": device_state(False)})
        real_sendall = sock.sendall

        def coalescing_sendall(data):
            real_sendall(data)
            if sock.outbox:
                sock.outbox[:] = [b"".join(sock.outbox)]
        sock.sendall = coalescing_sendall
        c, _ = client(sock)
        with c:
            with self.assertRaises(SeestarRpcError) as cm:
                c.park(timeout=60)
        self.assertIn("arm blocked", str(cm.exception))
        # Failure is seen from the coalesced event before any state poll.
        self.assertEqual(sock.methods().count("get_device_state"), 0)

    def test_park_that_never_closes_times_out(self):
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth, "scope_park": lambda m: [ok(m)],
            "get_device_state": device_state(False)})
        c, _ = client(sock)
        with c:
            with self.assertRaises(SeestarRpcError) as cm:
                c.park(timeout=10)
        self.assertIn("did not finish", str(cm.exception))

    def test_refused_park_is_an_error(self):
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth,
            "scope_park": lambda m: [{"id": m["id"], "code": 207,
                                      "error": "fail to operate"}]})
        c, _ = client(sock)
        with c:
            with self.assertRaises(SeestarRpcError) as cm:
                c.park()
        self.assertIn("207", str(cm.exception))

    def test_silent_port_is_an_error_not_a_hang(self):
        sock = FakeSeestarSocket({"get_verify_str": lambda m: []})
        clock = FakeClock()
        sock.recv = lambda n: (clock.sleep(5), (_ for _ in ()).throw(TimeoutError()))[1]
        c, _ = client(sock, clock=clock)
        with self.assertRaises(SeestarRpcError):
            c.open()
        self.assertTrue(sock.closed)

    def test_horizon_move_waits_for_open_arm(self):
        sock = FakeSeestarSocket({
            "get_verify_str": no_auth,
            "scope_move_to_horizon": lambda m: [ok(m)],
            "get_device_state": device_state(True, False)})
        c, _ = client(sock)
        with c:
            c.move_to_horizon()
        self.assertIn("scope_move_to_horizon", sock.methods())


class SeestarRpcAuthTests(unittest.TestCase):
    def challenge(self, m):
        return [ok(m, {"str": "CHALLENGE-123"})]

    def test_auth_firmware_without_key_refuses_clearly(self):
        sock = FakeSeestarSocket({"get_verify_str": self.challenge})
        c, _ = client(sock)
        with self.assertRaises(SeestarRpcAuthRequired) as cm:
            c.open()
        self.assertIn("rpc_key_path", str(cm.exception))
        self.assertEqual(sock.methods(), ["get_verify_str"])  # nothing else sent
        self.assertTrue(sock.closed)

    def _key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        fd, path = tempfile.mkstemp(suffix=".pem")
        with os.fdopen(fd, "wb") as fh:
            fh.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
        self.addCleanup(os.remove, path)
        return key, path

    def test_operator_key_signs_the_challenge(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        key, path = self._key()
        seen = {}

        def verify(m):
            seen.update(m["params"])
            return [ok(m, 0)]
        sock = FakeSeestarSocket({
            "get_verify_str": self.challenge, "verify_client": verify,
            "scope_park": lambda m: [ok(m)],
            "get_device_state": device_state(True)})
        c, _ = client(sock, key_path=path)
        with c:
            c.park()
        self.assertEqual(seen["data"], "CHALLENGE-123")
        key.public_key().verify(base64.b64decode(seen["sign"]), b"CHALLENGE-123",
                                padding.PKCS1v15(), hashes.SHA1())

    def test_encrypted_session_firmware_is_refused(self):
        _, path = self._key()
        sock = FakeSeestarSocket({
            "get_verify_str": self.challenge,
            "verify_client": lambda m: [ok(m, {"key_envelope": {"k": "x"}})]})
        c, _ = client(sock, key_path=path)
        with self.assertRaises(SeestarRpcUnsupported):
            c.open()
        self.assertNotIn("scope_park", sock.methods())

    def test_rejected_key_is_an_auth_error(self):
        _, path = self._key()
        sock = FakeSeestarSocket({
            "get_verify_str": self.challenge,
            "verify_client": lambda m: [{"id": m["id"], "code": 108,
                                         "error": "verify failed"}]})
        c, _ = client(sock, key_path=path)
        with self.assertRaises(SeestarRpcAuthRequired):
            c.open()


class SeestarHostGuardTests(unittest.TestCase):
    def test_public_and_loopback_hosts_are_refused_before_connecting(self):
        for host in ("8.8.8.8", "127.0.0.1", "seestar.local", "0.0.0.0"):
            factory = MagicMock()
            with self.assertRaises(SeestarRpcError):
                SeestarRpcClient(host, socket_factory=factory)
            factory.assert_not_called()
            with self.assertRaises(SeestarRpcError):
                SeestarNativeMount(host)


def _alpaca_err(code):
    e = AlpacaError.__new__(AlpacaError)
    Exception.__init__(e, f"err {code}")
    e.code = code
    return e


def _tel_without_park():
    t = Telescope.__new__(Telescope)
    t._c = MagicMock()
    t._c._put.side_effect = lambda action, **kw: (
        (_ for _ in ()).throw(_alpaca_err(NOT_IMPLEMENTED))
        if action in ("park", "unpark") else None)
    t._c._get.side_effect = lambda attr, **kw: False  # tracking off / atpark false
    return t


class TelescopeNativeParkTests(unittest.TestCase):
    def test_native_park_after_tracking_stop_reports_parked(self):
        t = _tel_without_park()
        native = MagicMock()
        t.set_native_mount(native)
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_PARKED)
        puts = [c.args[0] for c in t._c._put.call_args_list]
        self.assertEqual(puts, ["park", "tracking"])   # tracking still turned off
        native.park.assert_called_once_with()
        self.assertTrue(t.is_parked())                 # without trusting atpark
        self.assertIn("scope_park", t.last_park_detail)

    def test_rejected_tracking_stop_on_a_stopped_mount_still_closes_the_arm(self):
        # Starfront 2026-12-15: the S50 answered 1279 to Tracking=false with
        # tracking already off, and park gave up with the arm open.
        t = _tel_without_park()

        def put(action, **kw):
            if action in ("park", "unpark"):
                raise _alpaca_err(NOT_IMPLEMENTED)
            if action == "tracking":
                raise _alpaca_err(1279)

        t._c._put.side_effect = put
        native = MagicMock()
        t.set_native_mount(native)
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_PARKED)
        native.park.assert_called_once_with()

    def test_rejected_tracking_stop_on_a_tracking_mount_raises(self):
        t = _tel_without_park()

        def put(action, **kw):
            if action in ("park", "unpark"):
                raise _alpaca_err(NOT_IMPLEMENTED)
            if action == "tracking":
                raise _alpaca_err(1279)

        t._c._put.side_effect = put
        t._c._get.side_effect = lambda attr, **kw: True
        native = MagicMock()
        t.set_native_mount(native)
        clock = iter(i * 0.5 for i in range(1000))
        with patch("alpaca.telescope.time.sleep"), \
                patch("alpaca.telescope.time.monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(AlpacaError) as ctx:
                t.park()
        self.assertEqual(ctx.exception.code, 1279)
        native.park.assert_not_called()

    def test_native_failure_is_reported_not_faked(self):
        t = _tel_without_park()
        native = MagicMock()
        native.park.side_effect = SeestarRpcAuthRequired("firmware needs a key")
        t.set_native_mount(native)
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_TRACKING_STOPPED)
        self.assertFalse(t.is_parked())
        self.assertIn("firmware needs a key", t.last_park_detail)

    def test_no_native_parker_keeps_tracking_stop_with_reason(self):
        t = _tel_without_park()
        with patch("alpaca.telescope.time.sleep"):
            self.assertEqual(t.park(), PARK_TRACKING_STOPPED)
        self.assertIn("not implemented", t.last_park_detail)

    def test_alpaca_park_is_used_when_the_driver_has_it(self):
        t = Telescope.__new__(Telescope)
        t._c = MagicMock()
        t._c._get.return_value = True
        native = MagicMock()
        t.set_native_mount(native)
        self.assertEqual(t.park(), PARK_PARKED)
        native.park.assert_not_called()

    def test_motion_forgets_the_native_park(self):
        for move in (lambda t: t.begin_slew(1.0, 2.0),
                     lambda t: t.begin_slew_altaz(40.0, 180.0),
                     lambda t: t.move_axis(0, 1.0),
                     lambda t: t.set_tracking(True)):
            t = _tel_without_park()
            t.set_native_mount(MagicMock())
            with patch("alpaca.telescope.time.sleep"):
                t.park()
            self.assertTrue(t.is_parked())
            move(t)
            self.assertFalse(t.is_parked())

    def test_stopping_axis_keeps_the_native_park(self):
        t = _tel_without_park()
        t.set_native_mount(MagicMock())
        with patch("alpaca.telescope.time.sleep"):
            t.park()
        t.move_axis(0, 0.0)
        self.assertTrue(t.is_parked())

    def test_unpark_falls_back_to_native_horizon_move(self):
        t = _tel_without_park()
        native = MagicMock()
        t.set_native_mount(native)
        with patch("alpaca.telescope.time.sleep"):
            t.park()
        t.unpark()
        native.unpark.assert_called_once_with()
        self.assertFalse(t.is_parked())

    def test_unpark_without_native_still_raises(self):
        t = _tel_without_park()
        with self.assertRaises(AlpacaError):
            t.unpark()


class NativeMountSessionTests(unittest.TestCase):
    def test_each_park_uses_a_fresh_closed_session(self):
        rpc = MagicMock()
        rpc.__enter__.return_value = rpc
        factory = MagicMock(return_value=rpc)
        mount = SeestarNativeMount("10.0.0.7", key_path="/k.pem", timeout=33,
                                   client_factory=factory)
        mount.park()
        factory.assert_called_once_with("10.0.0.7", 4700, key_path="/k.pem")
        rpc.park.assert_called_once_with(timeout=33.0)
        rpc.__exit__.assert_called_once()


class AttachNativeParkTests(unittest.TestCase):
    def setUp(self):
        import src.dashboard as dash
        self.dash = dash

    def test_seestar_on_lan_gets_native_park(self):
        tel = MagicMock()
        self.assertTrue(self.dash._attach_seestar_native_park(
            tel, "172.22.6.32", "Seestar S50", {}))
        native = tel.set_native_mount.call_args.args[0]
        self.assertIsInstance(native, SeestarNativeMount)
        self.assertEqual(native.host, "172.22.6.32")

    def test_other_devices_and_opt_out_do_not(self):
        cases = [("172.22.6.32", "Telescope Simulator", {}),
                 ("172.22.6.32", "Seestar S50", {"seestar": {"native_park": False}}),
                 ("8.8.8.8", "Seestar S50", {})]
        for host, name, cfg in cases:
            tel = MagicMock()
            self.assertFalse(self.dash._attach_seestar_native_park(tel, host, name, cfg))
            tel.set_native_mount.assert_not_called()


class ParkRouteNativeTests(unittest.TestCase):
    def setUp(self):
        import src.dashboard as dash
        self.dash = dash
        self.client = dash.app.test_client()
        self.tel = MagicMock()
        self.tel.last_park_detail = "parked through the Seestar's native control"
        self.tel.is_parked.return_value = True
        patcher = patch.object(dash, "_tel", self.tel)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reply_carries_true_parked_state_and_detail(self):
        self.tel.park.return_value = "parked"
        reply = self.client.post("/api/telescope/park", json={"wait_s": 5})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.get_json(), {
            "ok": True, "result": "parked", "parked": True,
            "detail": "parked through the Seestar's native control"})

    def test_wait_s_lets_a_slow_park_finish(self):
        release = threading.Event()
        threading.Timer(0.2, release.set).start()
        self.tel.park.side_effect = lambda: release.wait(5) and "parked"
        with patch.object(self.dash, "_PARK_REPLY_WAIT_S", 0.01):
            reply = self.client.post("/api/telescope/park", json={"wait_s": 5})
        self.assertEqual(reply.get_json()["result"], "parked")

    def test_bad_wait_s_is_rejected(self):
        for bad in ("soon", float("nan")):
            reply = self.client.post(
                "/api/telescope/park",
                data=json.dumps({"wait_s": bad}).replace("NaN", '"NaN"')
                if bad != bad else json.dumps({"wait_s": bad}),
                content_type="application/json")
            self.assertEqual(reply.status_code, 400)
        self.tel.park.assert_not_called()


if __name__ == "__main__":
    unittest.main()
