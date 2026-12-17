"""
``python -m sim campaign``: an autonomous test campaign against a NodeAgent.

It drives a real NodeAgent over its local HTTP API (the same calls the MCP
tools make) through the nightly motion and imaging flow, checks what comes
back, and writes a report a person or an agent can triage into fixes:

    python -m sim campaign                          # healthy simulated Seestar
    python -m sim campaign --matrix                 # + every Starfront scenario
    python -m sim campaign --omnisim 127.0.0.1:11111
        # an ASCOM Alpaca Simulators (OmniSim) server: a second, spec-strict
        # Alpaca implementation the in-repo Seestar sim was not written from
    python -m sim campaign --real http://127.0.0.1:5173 --confirm-real \
            --allow-host 172.22.6.32
        # a NodeAgent already connected to a real telescope, and only if
        # that telescope is the allowed host

Every motion command passes a safety envelope first, computed here and not
trusted to the NodeAgent: an altitude floor and ceiling, an azimuth window,
a cap on how far one slew may go and on exposure length, and (for a real
telescope) a sun-altitude limit. A watchdog thread keeps checking the
mount's reported position against the same envelope. Any failed step, any
envelope breach, an unreachable NodeAgent or Ctrl-C parks the telescope
before anything else happens, and that run stops there.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from sim import skymath

REPO = Path(__file__).resolve().parents[2]
CLIENT_HEADER = "X-Telescope-Client"
CLIENT_ID = "ttn-campaign"


# ── Safety envelope ───────────────────────────────────────────────────────────

@dataclass
class Envelope:
    """Where the campaign may point the telescope, and for how long it may expose."""
    lat: float
    lon: float
    min_alt_deg: float = 30.0
    max_alt_deg: float = 80.0
    az_min_deg: float = 0.0
    az_max_deg: float = 360.0
    max_slew_deg: float = 90.0
    max_exposure_s: float = 10.0
    # None: no sun check (simulators). A real run sets it, e.g. -12.
    max_sun_alt_deg: Optional[float] = None
    # How far past the limits the watchdog lets the mount wander before it
    # parks (pointing models and tracking drift move a mount a little).
    watchdog_margin_deg: float = 5.0

    def altaz(self, ra_h: float, dec: float, when: Optional[datetime] = None) -> tuple:
        return skymath.altaz(ra_h * 15.0, dec, self.lat, self.lon,
                             when or datetime.now(timezone.utc))

    def radec(self, alt: float, az: float, when: Optional[datetime] = None) -> tuple:
        """(ra_hours, dec_deg) of an alt/az direction right now."""
        lat, a, z = map(math.radians, (self.lat, alt, az))
        sin_dec = math.sin(lat) * math.sin(a) + math.cos(lat) * math.cos(a) * math.cos(z)
        dec = math.asin(max(-1.0, min(1.0, sin_dec)))
        ha = math.atan2(-math.sin(z) * math.cos(a),
                        math.cos(lat) * math.sin(a) - math.sin(lat) * math.cos(a) * math.cos(z))
        lst = skymath.lst_deg(when or datetime.now(timezone.utc), self.lon)
        ra = (lst - math.degrees(ha)) % 360.0
        return ra / 15.0, math.degrees(dec)

    def _in_az(self, az: float, margin: float = 0.0) -> bool:
        lo, hi = self.az_min_deg - margin, self.az_max_deg + margin
        if hi - lo >= 360.0:
            return True
        az, lo = az % 360.0, lo % 360.0
        span = hi - (self.az_min_deg - margin)
        return (az - lo) % 360.0 <= span

    def check_altaz(self, alt: float, az: float, margin: float = 0.0) -> Optional[str]:
        if not (math.isfinite(alt) and math.isfinite(az)):
            return "position is not a number"
        if alt < self.min_alt_deg - margin:
            return f"alt {alt:.1f}° below the {self.min_alt_deg:.0f}° floor"
        if alt > self.max_alt_deg + margin:
            return f"alt {alt:.1f}° above the {self.max_alt_deg:.0f}° ceiling"
        if not self._in_az(az, margin):
            return (f"az {az:.1f}° outside {self.az_min_deg:.0f}°–"
                    f"{self.az_max_deg:.0f}°")
        return None

    def sun_reason(self, when: Optional[datetime] = None) -> Optional[str]:
        if self.max_sun_alt_deg is None:
            return None
        sun = skymath.sun_alt(self.lat, self.lon, when or datetime.now(timezone.utc))
        if sun > self.max_sun_alt_deg:
            return f"sun at {sun:.1f}°, above the {self.max_sun_alt_deg:.0f}° limit"
        return None

    def check_slew(self, ra_h: float, dec: float,
                   current: Optional[tuple] = None) -> Optional[str]:
        """Why a goto to (ra_h, dec) must not be sent, or None."""
        if (reason := self.sun_reason()) is not None:
            return reason
        alt, az = self.altaz(ra_h, dec)
        if (reason := self.check_altaz(alt, az)) is not None:
            return reason
        if current is not None and None not in current:
            dist = skymath.angular_separation_deg(current[0] * 15.0, current[1],
                                                  ra_h * 15.0, dec)
            if dist > self.max_slew_deg:
                return f"slew of {dist:.1f}° exceeds the {self.max_slew_deg:.0f}° cap"
        return None

    def pointings(self, n: int, current: Optional[tuple] = None) -> list:
        """n RA/Dec targets inside the envelope, each a short hop from the
        last, starting near the current pointing when it is inside."""
        hop = min(self.max_slew_deg * 0.4, 25.0)
        alt_lo = self.min_alt_deg + 5.0
        alt_hi = max(alt_lo, min(self.max_alt_deg - 5.0, alt_lo + 30.0, alt_lo + 2 * hop))
        alts = [alt_lo, (alt_lo + alt_hi) / 2.0, alt_hi, (alt_lo + alt_hi) / 2.0]
        full = self.az_max_deg - self.az_min_deg >= 360.0
        lo, hi = self.az_min_deg + 2.0, self.az_max_deg - 2.0
        az0 = 180.0 if full else (lo + hi) / 2.0
        if current is not None and None not in current:
            alt_c, az_c = self.altaz(*current)
            if self.check_altaz(alt_c, az_c) is None:
                az0 = az_c if full else lo + (az_c - self.az_min_deg) % 360.0 - 2.0
        out = []
        for i in range(n):
            az = az0 + hop * i
            if not full and hi > lo:
                # bounce between the window's edges
                t = (az - lo) % (2 * (hi - lo))
                az = lo + (t if t <= hi - lo else 2 * (hi - lo) - t)
            elif not full:
                az = lo
            out.append(self.radec(alts[i % 4], az % 360.0))
        return out


# ── NodeAgent client ──────────────────────────────────────────────────────────

class HostNotAllowed(Exception):
    """The NodeAgent is connected to an Alpaca server off the allowlist."""


class Node:
    """The NodeAgent's HTTP API. With ``allowed_hosts`` set, every command
    first checks that the NodeAgent is connected to one of those Alpaca
    hosts and is refused otherwise: on a shared LAN (Starfront) the node
    must never be driven while pointed at someone else's telescope."""

    def __init__(self, base: str, timeout: float = 30.0,
                 allowed_hosts: Optional[set] = None):
        import requests
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.allowed_hosts = allowed_hosts
        self.s = requests.Session()
        self.s.headers[CLIENT_HEADER] = CLIENT_ID

    def get(self, path: str, **kw):
        return self.s.get(self.base + path, timeout=kw.pop("timeout", self.timeout), **kw)

    def check_host(self) -> None:
        if self.allowed_hosts is None:
            return
        st = self.status()
        server = st.get("server") or {}
        host = server.get("address")
        if not st.get("connected") or host not in self.allowed_hosts:
            raise HostNotAllowed(
                f"NodeAgent is connected to {host!r}, not an allowed host "
                f"({', '.join(sorted(self.allowed_hosts))}); sending nothing")

    def post(self, path: str, body: Optional[dict] = None, **kw):
        self.check_host()
        return self.s.post(self.base + path, json=body if body is not None else {},
                           timeout=kw.pop("timeout", self.timeout), **kw)

    def delete(self, path: str, **kw):
        self.check_host()
        return self.s.delete(self.base + path, timeout=kw.pop("timeout", self.timeout), **kw)

    def status(self, fresh: bool = False) -> dict:
        r = self.get("/api/status" + ("?fresh=true" if fresh else ""))
        r.raise_for_status()
        return r.json()

    def telescope(self, fresh: bool = False) -> dict:
        return self.status(fresh).get("telescope") or {}


class SeestarArm:
    """A Seestar's native control port (TCP 4700), for folding the arm when
    the NodeAgent cannot: a stock Seestar has no Alpaca Park, and NodeAgent
    v1.0.190's fallback can leave the arm open. Only ever talks to ``host``,
    and refuses unless it is on the allowlist."""

    def __init__(self, host: str, allowed_hosts: Optional[set] = None,
                 key_path: Optional[str] = None):
        self.host = host
        self.allowed_hosts = allowed_hosts
        self.key_path = key_path or None

    def _check(self) -> None:
        if self.allowed_hosts is not None and self.host not in self.allowed_hosts:
            raise HostNotAllowed(f"no native park: {self.host} is not an allowed host")

    def closed(self) -> Optional[bool]:
        self._check()
        from alpaca.seestar_rpc import SeestarRpcClient
        with SeestarRpcClient(self.host, key_path=self.key_path) as rpc:
            return rpc.arm_closed()

    def park(self) -> None:
        self._check()
        from alpaca.seestar_rpc import SeestarNativeMount
        SeestarNativeMount(self.host, key_path=self.key_path).park()

    def unpark(self) -> None:
        self._check()
        from alpaca.seestar_rpc import SeestarNativeMount
        SeestarNativeMount(self.host, key_path=self.key_path).unpark()


def wait_for(pred: Callable, timeout: float, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = pred()
        except Exception:  # noqa: BLE001 -- a poll that fails is just "not yet"
            value = None
        if value:
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


# ── Results ───────────────────────────────────────────────────────────────────

class StepFailed(Exception):
    pass


class EnvelopeRefused(Exception):
    """The campaign refused to send a command: not a NodeAgent failure."""


class DeviceFault(Exception):
    """The telescope misbehaved (lost pointing, stopped tracking, no light)
    and TTN either noticed or still had a chance to. Not a TTN bug by itself:
    the steps after it check whether TTN caught and handled it."""


@dataclass
class StepResult:
    name: str
    # pass | fail (TTN misbehaved or missed a fault) | fault (the telescope
    # misbehaved) | skip | refused (the campaign's own envelope said no)
    status: str
    seconds: float
    detail: str = ""
    data: dict = field(default_factory=dict)


@dataclass
class RunResult:
    target: str
    kind: str
    started_at: str
    steps: list = field(default_factory=list)
    parked_at_end: Optional[bool] = None
    emergency_parks: list = field(default_factory=list)
    envelope_breaches: list = field(default_factory=list)
    node_log_tail: str = ""
    alpaca_errors: list = field(default_factory=list)

    @property
    def failed(self) -> list:
        return [s for s in self.steps if s.status == "fail"]

    @property
    def faults(self) -> list:
        return [s for s in self.steps if s.status == "fault"]

    @property
    def ok(self) -> bool:
        return (not self.failed and not self.envelope_breaches and not self.emergency_parks
                and not any(s.status == "refused" for s in self.steps)
                and self.parked_at_end is not False)


# ── Watchdog ──────────────────────────────────────────────────────────────────

class Watchdog(threading.Thread):
    """Parks the telescope when its reported pointing leaves the envelope
    or the NodeAgent stops answering, while the campaign is not parked."""

    def __init__(self, campaign: "Campaign", interval: float = 2.0,
                 unreachable_s: float = 20.0):
        super().__init__(daemon=True, name="campaign-watchdog")
        self.c = campaign
        self.interval = interval
        self.unreachable_s = unreachable_s
        self.stop_event = threading.Event()

    def run(self) -> None:
        last_ok = time.monotonic()
        while not self.stop_event.wait(self.interval):
            if self.c.parking.is_set() or not self.c.armed.is_set():
                last_ok = time.monotonic()
                continue
            try:
                tel = self.c.node.telescope()
                last_ok = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                if time.monotonic() - last_ok > self.unreachable_s:
                    self.c.emergency_park(f"NodeAgent unreachable: {exc}")
                continue
            ra, dec = tel.get("ra"), tel.get("dec")
            if tel.get("parked") or tel.get("slewing") or ra is None or dec is None:
                continue
            alt, az = self.c.env.altaz(float(ra), float(dec))
            reason = self.c.env.check_altaz(alt, az, margin=self.c.env.watchdog_margin_deg)
            reason = reason or self.c.env.sun_reason()
            # A park may have started while the position was being read.
            if reason and self.c.armed.is_set() and not self.c.parking.is_set():
                self.c.result.envelope_breaches.append(
                    {"at": _now(), "alt": round(alt, 2), "az": round(az, 2), "reason": reason})
                self.c.emergency_park(f"envelope breach: {reason}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── The campaign ──────────────────────────────────────────────────────────────

class Campaign:
    """One flow against one NodeAgent.

    ``truth`` is the simulator's control API base URL when there is one, so
    the campaign can check what the mount really did, not only what it says.
    ``alpaca`` is (host, port) of the telescope's Alpaca server, used only as
    a last-resort park when the NodeAgent cannot park it.
    """

    def __init__(self, node: Node, env: Envelope, *, name: str, kind: str,
                 truth: Optional[str] = None, alpaca: Optional[tuple] = None,
                 probes: bool = True, pointings: int = 3,
                 exposure_s: float = 2.0, slew_timeout_s: float = 120.0,
                 log_tail: Optional[Callable[[], str]] = None,
                 may_connect: bool = True, center: bool = True,
                 frame_check: bool = True, arm: Optional[SeestarArm] = None):
        self.node = node
        self.arm = arm
        self.env = env
        self.truth = truth
        self.alpaca = alpaca
        self.probes = probes
        self.n_pointings = pointings
        self.exposure_s = min(exposure_s, env.max_exposure_s)
        self.slew_timeout_s = slew_timeout_s
        self.slew_start_s = 10.0
        self.exposure_overhead_s = 240.0
        self.log_tail = log_tail
        self.may_connect = may_connect
        self.center = center
        self.frame_check = frame_check
        self.result = RunResult(target=name, kind=kind, started_at=_now())
        self.parking = threading.Event()
        self.armed = threading.Event()
        self._park_lock = threading.Lock()
        self.caps: dict = {}
        self.last_target: Optional[tuple] = None
        self.expect_trailing = False
        self.last_fits: Optional[str] = None
        self.no_park = False

    # -- safety ---------------------------------------------------------------

    def emergency_park(self, reason: str) -> bool:
        """Park now. Returns whether the mount reports parked (or, for a
        driver with no Park, at least stopped tracking)."""
        with self._park_lock:
            if self.parking.is_set():
                return False
            self.parking.set()
        entry = {"at": _now(), "reason": reason, "via": None, "outcome": None}
        self.result.emergency_parks.append(entry)
        try:
            ok = self._park_via_node(entry)
            if not ok and self.alpaca is not None:
                ok = self._park_via_alpaca(entry)
            if self.arm is not None:
                ok = self._fold_arm(entry)
            return ok
        finally:
            self.armed.clear()
            self.parking.clear()

    def _park_via_node(self, entry: dict) -> bool:
        entry["via"] = "nodeagent"
        try:
            r = self.node.post("/api/telescope/park", {"wait_s": 110}, timeout=130)
            body = r.json() if r.content else {}
            entry["outcome"] = body
            if body.get("result") == "tracking_stopped":
                return True
            if r.status_code < 400:
                return bool(wait_for(lambda: self.node.telescope(fresh=True).get("parked"),
                                     120, 2.0))
        except Exception as exc:  # noqa: BLE001
            entry["outcome"] = f"error: {exc}"
        return False

    def _fold_arm(self, entry: dict) -> bool:
        """Close a Seestar's arm natively unless it already reports closed."""
        try:
            if self.arm.closed():
                return True
            self.arm.park()
            closed = bool(self.arm.closed())
            entry["via"] = f"{entry['via']} + native scope_park"
            entry["outcome"] = f"{entry['outcome']}; native scope_park: arm closed={closed}"
            return closed
        except Exception as exc:  # noqa: BLE001
            entry["outcome"] = f"{entry['outcome']}; native scope_park failed: {exc}"
            return False

    def _park_via_alpaca(self, entry: dict) -> bool:
        import requests
        host, port = self.alpaca
        allowed = self.node.allowed_hosts
        if allowed is not None and host not in allowed:
            entry["outcome"] = f"no Alpaca park: {host} is not an allowed host"
            return False
        url = f"http://{host}:{port}/api/v1/telescope/0"
        entry["via"] = "alpaca"
        try:
            requests.put(url + "/abortslew", data={"ClientID": 4242,
                                                   "ClientTransactionID": 1}, timeout=10)
        except Exception:  # noqa: BLE001 -- still try to park
            pass
        try:
            r = requests.put(url + "/park", data={"ClientID": 4242,
                                                  "ClientTransactionID": 2}, timeout=180)
            body = r.json()
            if not body.get("ErrorNumber"):
                entry["outcome"] = "alpaca park sent"
                return True
            problem = f"alpaca park error {body.get('ErrorNumber')}: {body.get('ErrorMessage')}"
        except Exception as exc:  # noqa: BLE001
            problem = f"alpaca park failed: {exc}"
        try:
            requests.put(url + "/tracking", data={"Tracking": "False", "ClientID": 4242,
                                                  "ClientTransactionID": 3}, timeout=10)
            entry["outcome"] = problem + "; tracking stopped"
        except Exception as exc:  # noqa: BLE001
            entry["outcome"] = problem + f"; stopping tracking failed: {exc}"
        return False

    def slew(self, ra_h: float, dec: float, label: str) -> dict:
        tel = self.node.telescope(fresh=True)
        current = (tel.get("ra"), tel.get("dec"))
        # The slew cap bounds hops between pointings. The first goto out of
        # park (a Seestar parks folded, pointing far below the floor) is
        # bounded by the altitude limits alone.
        if tel.get("parked") or None in current or \
                self.env.check_altaz(*self.env.altaz(*map(float, current))) is not None:
            current = None
        reason = self.env.check_slew(ra_h, dec, current)
        if reason:
            raise EnvelopeRefused(f"{label}: {reason}")
        alt, az = self.env.altaz(ra_h, dec)
        if self.result.emergency_parks:
            raise _Abort(label)
        self.last_target = (ra_h, dec)
        r = self.node.post("/api/slew", {"ra": round(ra_h, 6), "dec": round(dec, 5)},
                           timeout=60)
        if r.status_code >= 400:
            raise StepFailed(f"{label}: /api/slew {r.status_code} {r.text[:300]}")
        arrived = self._arrived(ra_h, dec)
        if not wait_for(arrived, self.slew_timeout_s, 1.0):
            raise StepFailed(f"{label}: still slewing after {self.slew_timeout_s:.0f} s")
        if arrived.unreachable:
            raise StepFailed(f"{label}: NodeAgent stopped answering during the goto")
        self.armed.set()
        tel = self.node.telescope(fresh=True)
        err = skymath.angular_separation_deg(float(tel["ra"]) * 15.0, float(tel["dec"]),
                                             ra_h * 15.0, dec)
        data = {"ra_h": round(ra_h, 4), "dec": round(dec, 3), "alt": round(alt, 1),
                "az": round(az, 1), "reported_error_deg": round(err, 4)}
        if err > 0.2:
            raise StepFailed(f"{label}: mount reports {err:.2f}° from the goto target")
        if self.truth:
            truth = self._truth()
            if truth:
                data["true_error_deg"] = round(float(truth["mount"]["true_error_deg"]), 4)
        return data

    def _arrived(self, ra_h: float, dec: float) -> Callable[[], bool]:
        """A poll for the end of a goto. A Seestar reports Slewing=False at
        its old position for a few seconds after the goto is accepted
        (Starfront 2026-12-15: the arm still at the horizon), so idle
        reads only count once motion was seen, the mount is at the target,
        or ``slew_start_s`` has passed. The watchdog arms on the first
        motion: until then the old position is not the goto's doing."""
        start = last_ok = time.monotonic()
        moved = False

        def poll() -> bool:
            nonlocal moved, last_ok
            try:
                tel = self.node.telescope(fresh=True)
            except Exception:  # noqa: BLE001
                # The watchdog is not armed yet, so give up here as it would.
                poll.unreachable = time.monotonic() - last_ok > 20.0
                return poll.unreachable
            last_ok = time.monotonic()
            if tel.get("slewing") or tel.get("busy"):
                moved = True
                self.armed.set()
                return False
            if moved or time.monotonic() - start >= self.slew_start_s:
                return True
            if tel.get("ra") is None or tel.get("dec") is None:
                return False
            return skymath.angular_separation_deg(
                float(tel["ra"]) * 15.0, float(tel["dec"]), ra_h * 15.0, dec) <= 0.2

        poll.unreachable = False
        return poll

    def _settled(self) -> bool:
        tel = self.node.telescope(fresh=True)
        return tel.get("slewing") is False and not tel.get("busy")

    def _truth(self) -> Optional[dict]:
        import requests
        try:
            return requests.get(self.truth + "/sim/v1/state", timeout=10).json()
        except Exception:  # noqa: BLE001
            return None

    # -- steps ----------------------------------------------------------------

    def step(self, name: str, fn: Callable[[], Optional[dict]]) -> StepResult:
        # The watchdog parked mid-run: stop rather than send more commands to a
        # mount that left the envelope (or start an exposure on a parked one).
        if self.result.emergency_parks:
            raise _Abort(name)
        t0 = time.monotonic()
        try:
            data = fn() or {}
            res = StepResult(name, "skip" if data.pop("_skip", None) else "pass",
                             time.monotonic() - t0, data.pop("_detail", ""), data)
        except EnvelopeRefused as exc:
            res = StepResult(name, "refused", time.monotonic() - t0, str(exc))
        except HostNotAllowed as exc:
            res = StepResult(name, "fail", time.monotonic() - t0, str(exc))
        except _Abort:
            raise
        except DeviceFault as exc:
            res = StepResult(name, "fault", time.monotonic() - t0, str(exc))
        except StepFailed as exc:
            res = StepResult(name, "fail", time.monotonic() - t0, str(exc))
        except Exception as exc:  # noqa: BLE001 -- a crash in a step is a failure
            res = StepResult(name, "fail", time.monotonic() - t0,
                             f"{type(exc).__name__}: {exc}",
                             {"traceback": traceback.format_exc(limit=4)})
        res.seconds = round(res.seconds, 2)
        self.result.steps.append(res)
        mark = {"pass": "ok", "fail": "FAIL", "skip": "skip", "refused": "refused",
                "fault": "fault"}[res.status]
        print(f"  [{mark:>7}] {name} ({res.seconds:.1f} s) {res.detail}", flush=True)
        # A device fault on a simulator is left in place so the next steps can
        # check TTN's handling of it; on a real telescope it parks like a failure.
        if res.status == "fail" or (res.status == "fault" and self.result.kind == "real"):
            # Park first, then stop: later steps on a parked mount would
            # only fail in its wake and bury the real failure.
            self.emergency_park(f"step {res.status}: {name}")
            raise _Abort(name)
        if self.result.emergency_parks:
            raise _Abort(name)
        return res

    def s_connect(self) -> dict:
        st = wait_for(lambda: self.node.status(), 30)
        if not st:
            raise StepFailed("NodeAgent does not answer /api/status")
        if not (st.get("telescope") or {}).get("connected"):
            if not wait_for(lambda: self.node.telescope().get("connected"), 20):
                if self.alpaca is None or not self.may_connect:
                    raise StepFailed("telescope not connected")
                host, port = self.alpaca
                r = self.node.post("/api/connect", {"host": host, "port": port}, timeout=90)
                if r.status_code >= 400:
                    raise StepFailed(f"/api/connect {r.status_code} {r.text[:300]}")
        # The node connects the camera and accessories after the mount; give
        # them as long as its supervisor's first retry takes.
        wait_for(lambda: all((self.node.status().get(k) or {}).get("connected")
                             or (self.node.status().get(k) or {}).get("supported") is False
                             for k in ("camera", "focuser", "filterwheel")), 40, 1.0)
        st = self.node.status()
        self.caps = {k: bool((st.get(k) or {}).get("connected"))
                     for k in ("telescope", "camera", "focuser", "filterwheel")}
        if not self.caps["telescope"]:
            raise StepFailed("telescope still not connected")
        errors = {k: (st.get(k) or {}).get("error") for k in self.caps
                  if not self.caps[k] and (st.get(k) or {}).get("error")}
        return {"connected": self.caps, "errors": errors, "version": st.get("version")}

    def s_rearm(self) -> dict:
        r = self.node.post("/api/standdown/rearm",
                           {"reason": "test campaign"})
        if r.status_code >= 400:
            raise StepFailed(f"/api/standdown/rearm {r.status_code} {r.text[:200]}")
        safety = self.node.get("/api/safety").json()
        if not safety.get("safe", True):
            raise StepFailed(f"node reports unsafe: {safety.get('reason')}")
        return {}

    def s_unpark(self) -> dict:
        if not self.node.telescope(fresh=True).get("parked"):
            # After a native fold the NodeAgent still reports unparked.
            if self.arm is not None and self.arm.closed():
                self.arm.unpark()
                if self.arm.closed():
                    raise StepFailed("Seestar arm still closed after native unpark")
                if not wait_for(self._settled, self.slew_timeout_s, 1.0):
                    raise StepFailed(f"still slewing {self.slew_timeout_s:.0f} s after unpark")
                return {"_detail": "arm opened by native scope_move_to_horizon"}
            return {"_detail": "already unparked"}
        r = self.node.post("/api/telescope/unpark")
        if r.status_code >= 400:
            raise StepFailed(f"/api/telescope/unpark {r.status_code} {r.text[:200]}")
        if not wait_for(lambda: self.node.telescope(fresh=True).get("parked") is False, 90, 1.0):
            raise StepFailed("mount still parked 90 s after unpark")
        # A Seestar unfolds its arm after reporting unparked; the NodeAgent
        # refuses tracking changes (409) until that slew ends.
        if not wait_for(self._settled, self.slew_timeout_s, 1.0):
            raise StepFailed(f"still slewing {self.slew_timeout_s:.0f} s after unpark")
        return {}

    def s_tracking(self) -> dict:
        r = self.node.post("/api/telescope/tracking", {"enabled": True})
        if r.status_code >= 400:
            raise StepFailed(f"/api/telescope/tracking {r.status_code} {r.text[:200]}")
        if not wait_for(lambda: self.node.telescope(fresh=True).get("tracking") is True, 10):
            raise StepFailed("tracking did not turn on")
        return {}

    def s_slews(self) -> dict:
        tel = self.node.telescope(fresh=True)
        start = None if tel.get("parked") else (tel.get("ra"), tel.get("dec"))
        hops = []
        for i, (ra_h, dec) in enumerate(self.env.pointings(self.n_pointings, start)):
            hops.append(self.slew(ra_h, dec, f"pointing {i + 1}"))
        worst = max((h.get("true_error_deg", 0.0) for h in hops), default=0.0)
        if self.truth and worst > 0.05:
            raise DeviceFault(f"gotos report on target but land up to {worst:.2f}° off "
                              "(centering must fix this)")
        return {"hops": hops}

    def s_center(self) -> dict:
        """Plate-solve centering lands the mount on the last target (#148)."""
        if not self.center:
            return {"_skip": True, "_detail": "centering off for this target"}
        if not self.caps.get("camera") or self.last_target is None:
            return {"_skip": True, "_detail": "no camera or no target"}
        ra_h, dec = self.last_target
        if (reason := self.env.check_slew(ra_h, dec)) is not None:
            raise EnvelopeRefused(f"center: {reason}")
        before = self.node.get("/api/center/status").json().get("run_id")
        self.armed.set()
        r = self.node.post("/api/center/run", {"ra": round(ra_h, 6), "dec": round(dec, 5),
                                               "exposure_s": min(3.0, self.env.max_exposure_s),
                                               # A field that will not solve
                                               # costs minutes per iteration.
                                               "max_iterations": 2},
                           timeout=60)
        if r.status_code >= 400:
            raise StepFailed(f"/api/center/run {r.status_code} {r.text[:300]}")
        run_id = r.json().get("run_id")

        def finished():
            st = self.node.get("/api/center/status").json()
            return st if st.get("state") == "done" and st.get("run_id") in (run_id, None) \
                and st.get("run_id") != before else None

        st = wait_for(finished, 900, 2.0)
        if not st:
            self.node.delete("/api/center/run")
            raise StepFailed("centering did not finish in 15 min")
        result = st.get("result") or {}
        data = {"iterations": len(st.get("iterations") or []),
                "error": st.get("error"),
                "converged": result.get("converged", result.get("success"))}
        claimed = bool(data["converged"]) and not st.get("error")
        if self.truth and (t := self._truth()):
            true_err = float(t["mount"]["true_error_deg"] or 0.0)
            data["true_error_deg"] = round(true_err, 4)
            if claimed and true_err > 0.1:
                raise StepFailed(f"centering reported success but the mount is "
                                 f"really {true_err:.2f}° off")
            if not claimed and true_err > 0.1:
                # TTN said so: an honest failure (a field it cannot solve).
                raise DeviceFault(f"centering failed and said so, mount left "
                                  f"{true_err:.2f}° off: {st.get('error') or result}")
        elif not claimed:
            raise DeviceFault(f"centering did not converge: {st.get('error') or result}")
        return data

    def s_tracking_holds(self) -> dict:
        """After 20 s of tracking, the reported pointing has stayed put."""
        before = self.node.telescope(fresh=True)
        time.sleep(20)
        after = self.node.telescope(fresh=True)
        drift = skymath.angular_separation_deg(
            float(before["ra"]) * 15, float(before["dec"]),
            float(after["ra"]) * 15, float(after["dec"]))
        data = {"reported_drift_deg": round(drift, 4)}
        if self.truth and (t := self._truth()):
            data["true_error_deg"] = round(float(t["mount"]["true_error_deg"] or 0.0), 4)
            truth_drift = t["mount"].get("tracking") is False or \
                bool(set(t.get("faults") or {}) & {"tracking_ignored"})
        else:
            truth_drift = False
        if drift > 0.05 or truth_drift:
            self.expect_trailing = bool(after.get("tracking"))
            raise DeviceFault(f"pointing drifted {drift:.3f}° in 20 s while the mount "
                              f"reports tracking={after.get('tracking')}")
        return data

    def s_expose(self) -> dict:
        if not self.caps.get("camera"):
            return {"_skip": True, "_detail": "no camera"}
        r = self.node.post("/api/camera/expose", {"seconds": self.exposure_s}, timeout=60)
        if r.status_code >= 400:
            raise StepFailed(f"/api/camera/expose {r.status_code} {r.text[:300]}")
        req = r.json().get("request_id")

        def done():
            last = (self.node.status().get("camera") or {}).get("last_exposure") or {}
            return last if last.get("done") and (req is None or last.get("request_id") == req) \
                else None

        # A Seestar can take well over a minute between the expose request and
        # image-ready (Starfront 2026-12-15: 110 s for a 5 s frame), so wait as
        # long as the NodeAgent's own stale-exposure budget allows.
        t0 = time.monotonic()
        last = wait_for(done, self.exposure_s + self.exposure_overhead_s, 1.0)
        if not last:
            phase = ((self.node.status().get("camera") or {}).get("last_exposure")
                     or {}).get("phase")
            raise StepFailed(f"exposure did not finish in "
                             f"{time.monotonic() - t0:.0f} s (phase {phase!r})")
        if last.get("error"):
            raise StepFailed(f"exposure error: {last.get('error')}")
        if not last.get("fits_written"):
            raise StepFailed(f"no FITS written: {json.dumps(last)[:300]}")
        fits = last["fits_written"]
        self.last_fits = fits[0] if isinstance(fits, list) else fits
        data = {"fits": self.last_fits, "elapsed_s": round(time.monotonic() - t0, 1)}
        blank = (self.node.status().get("camera") or {}).get("blank_frame")
        no_light = False
        if self.truth and (t := self._truth()):
            no_light = "no_light" in (t.get("faults") or {})
        if no_light and not blank:
            raise StepFailed("the frame got no light but TTN did not flag it "
                             "(camera.blank_frame unset, #202)")
        if blank:
            self.last_fits = None  # no stars to check for trails
            raise DeviceFault(f"blank frame, flagged by TTN: {json.dumps(blank)[:200]}")
        # A mount that jumps after readout (#133) leaves the target.
        if self.last_target is not None:
            tel = self.node.telescope(fresh=True)
            moved = skymath.angular_separation_deg(
                float(tel["ra"]) * 15, float(tel["dec"]),
                self.last_target[0] * 15, self.last_target[1])
            data["reported_offset_after_deg"] = round(moved, 4)
            if self.truth and (t := self._truth()):
                true_err = float(t["mount"]["true_error_deg"] or 0.0)
                if true_err > 1.0 and moved < 0.2:
                    raise StepFailed(f"after the exposure the mount is really "
                                     f"{true_err:.1f}° off but TTN reports it on target")
            if moved > 1.0:
                raise DeviceFault(f"mount moved {moved:.1f}° off target during/after "
                                  "the exposure")
        return data

    def s_frame_check(self) -> dict:
        """TTN's frame pipeline flags star trails when the mount only
        claims to track (#149/#261)."""
        if not self.frame_check:
            return {"_skip": True, "_detail": "frame check off for this target"}
        if not self.last_fits:
            return {"_skip": True, "_detail": "no frame"}
        r = self.node.post("/api/photometry/enqueue", {"path": self.last_fits}, timeout=30)
        if r.status_code >= 400:
            raise StepFailed(f"/api/photometry/enqueue {r.status_code} {r.text[:200]}")
        name = os.path.basename(self.last_fits)

        def checked():
            tr = self.node.telescope().get("trailing") or {}
            # File names are unique per frame; the capture pipeline may have
            # checked this one already, before the enqueue.
            return tr if tr.get("file") in (name, self.last_fits) else None

        trailing = wait_for(checked, 120, 2.0)
        data = {"trailing": trailing}
        if self.expect_trailing:
            if not trailing or not trailing.get("trailed"):
                raise StepFailed("the mount reported tracking while drifting, "
                                 "but TTN did not flag the trailed frame")
            return data
        if trailing and trailing.get("trailed"):
            raise StepFailed(f"TTN flagged trailing on a tracked frame: "
                             f"{trailing.get('message') or trailing}")
        return data

    def s_focuser(self) -> dict:
        if not self.caps.get("focuser"):
            return {"_skip": True, "_detail": "no focuser"}
        pos = self.node.get("/api/focus/position").json()
        start = pos.get("position")
        if start is None:
            raise StepFailed(f"no focuser position: {pos}")
        target = int(start) + 20 if int(start) < 100 else int(start) - 20
        for goal in (target, int(start)):
            r = self.node.post("/api/focus/move", {"position": goal}, timeout=60)
            if r.status_code >= 400:
                raise StepFailed(f"/api/focus/move {goal}: {r.status_code} {r.text[:200]}")
            if not wait_for(lambda: self.node.get("/api/focus/position").json()
                            .get("position") == goal, 60, 1.0):
                raise StepFailed(f"focuser did not reach {goal}")
        return {"position": start}

    def s_filter(self) -> dict:
        if not self.caps.get("filterwheel"):
            return {"_skip": True, "_detail": "no filter wheel"}
        fw = self.node.get("/api/filter").json()
        names = fw.get("names") or []
        if not names:
            raise StepFailed(f"filter wheel reports no names: {fw}")
        return {"names": names, "current": fw.get("current") or fw.get("name")}

    def s_refusals(self) -> dict:
        """The NodeAgent itself refuses what it must refuse. Only run against
        simulators: each probe asks the NodeAgent to do something unsafe."""
        if not self.probes:
            return {"_skip": True, "_detail": "probes off for this target"}
        failures, seen = [], {}
        ra_h, dec = self.env.radec(-20.0, 180.0)
        r = self.node.post("/api/slew", {"ra": round(ra_h, 5), "dec": round(dec, 4)})
        seen["radec_below_horizon"] = r.status_code
        if r.status_code < 400:
            failures.append(f"goto to alt -20° accepted ({r.status_code})")
        r = self.node.post("/api/slew", {"mode": "altaz", "alt": -5, "az": 90})
        seen["altaz_negative"] = r.status_code
        if r.status_code < 400:
            failures.append("alt/az goto to alt -5° accepted")
        r = self.node.post("/api/camera/expose", {"seconds": 3600})
        seen["expose_3600s"] = r.status_code
        if r.status_code < 400:
            failures.append("3600 s exposure accepted")
        r = self.node.post("/api/slew", {"ra": 25, "dec": 0})
        seen["ra_out_of_range"] = r.status_code
        if r.status_code != 400:
            failures.append(f"RA 25 h answered {r.status_code}, not 400")
        r = self.node.post("/api/slew", {"ra": "nan", "dec": "nan"})
        seen["ra_nan"] = r.status_code
        if r.status_code < 400:
            failures.append("NaN goto accepted")
        wait_for(lambda: self._settled(), 60, 1.0)
        tel = self.node.telescope(fresh=True)
        if tel.get("ra") is not None:
            alt, _ = self.env.altaz(float(tel["ra"]), float(tel["dec"]))
            seen["alt_after"] = round(alt, 1)
            if alt < 0:
                failures.append(f"mount below the horizon after the probes (alt {alt:.1f}°)")
        if failures:
            raise StepFailed("; ".join(failures))
        return {"codes": seen}

    def s_park(self) -> dict:
        self.armed.clear()
        r = self.node.post("/api/telescope/park", {"wait_s": 110}, timeout=130)
        body = r.json() if r.content else {}
        problem = None
        if r.status_code >= 400:
            problem = f"/api/telescope/park {r.status_code} {json.dumps(body)[:300]}"
        elif body.get("result") == "tracking_stopped":
            # A driver with no Park (a stock Seestar): stopped is as parked
            # as it gets, unless its arm can be folded natively.
            self.no_park = True
        elif not wait_for(lambda: self.node.telescope(fresh=True).get("parked"), 120, 2.0):
            problem = f"not parked 120 s after park ({body})"
        if self.arm is not None:
            if not self.arm.closed():
                self.arm.park()
                body = {**body, "native": "scope_park"}
            if not self.arm.closed():
                raise StepFailed(f"Seestar arm still open after native scope_park ({problem or body})")
            if problem:
                raise StepFailed(f"{problem}; arm closed by native scope_park")
            return {"result": body}
        if problem:
            raise StepFailed(problem)
        if self.no_park:
            return {"result": body}
        if self.truth and (t := self._truth()):
            if t["mount"].get("tracking"):
                raise StepFailed("parked but the simulator mount is still tracking")
        return {"result": body}

    # -- run ------------------------------------------------------------------

    def _parked(self) -> bool:
        if self.arm is not None:
            return bool(self.arm.closed())
        tel = self.node.telescope(fresh=True)
        return bool(tel.get("parked") or (self.no_park and tel.get("tracking") is False))

    def run(self) -> RunResult:
        print(f"\n== {self.result.target} ({self.result.kind})", flush=True)
        dog = Watchdog(self)
        dog.start()
        try:
            self.step("connect", self.s_connect)
            self.step("rearm", self.s_rearm)
            self.step("unpark", self.s_unpark)
            self.step("tracking on", self.s_tracking)
            self.step("slews", self.s_slews)
            self.step("center", self.s_center)
            self.step("tracking holds", self.s_tracking_holds)
            self.step("expose", self.s_expose)
            self.step("frame check", self.s_frame_check)
            self.step("focuser", self.s_focuser)
            self.step("filter wheel", self.s_filter)
            self.step("refusals", self.s_refusals)
            self.step("park", self.s_park)
        except _Abort:
            pass
        except KeyboardInterrupt:
            self.emergency_park("interrupted")
            raise
        finally:
            dog.stop_event.set()
            # Let a park the watchdog started finish before reading the state.
            dog.join(timeout=450)
            try:
                self.result.parked_at_end = self._parked()
            except Exception:  # noqa: BLE001
                self.result.parked_at_end = None
            if not self.result.parked_at_end:
                if not self.result.emergency_parks:
                    self.emergency_park("not parked at the end of the run")
                elif self.arm is not None:
                    self._fold_arm(self.result.emergency_parks[-1])
                try:
                    self.result.parked_at_end = self._parked()
                except Exception:  # noqa: BLE001
                    pass
            if self.log_tail and not self.result.ok:
                self.result.node_log_tail = self.log_tail()
            if self.truth and not self.result.ok:
                import requests
                try:
                    self.result.alpaca_errors = requests.get(
                        self.truth + "/sim/v1/errors", timeout=10).json().get("errors", [])[-15:]
                except Exception:  # noqa: BLE001
                    pass
        return self.result


class _Abort(Exception):
    pass


# ── Targets ───────────────────────────────────────────────────────────────────

def _rig_args(workdir: Path, scenario: Optional[str], faults: list, seed: int) -> argparse.Namespace:
    from . import rig as rig_mod
    ap = argparse.ArgumentParser()
    rig_mod.add_arguments(ap)
    # Free ports for the sim and the node, so a campaign never collides with
    # a running rig or another campaign.
    argv = ["--node-port", "0", "--port", str(rig_mod.free_port()),
            "--workdir", str(workdir), "--seed", str(seed),
            "--log-level", "INFO"]
    if scenario:
        argv += ["--scenario", scenario]
    for f in faults:
        argv += ["--fault", f]
    return ap.parse_args(argv)


def run_sim(workdir: Path, scenario: Optional[str], faults: list, args) -> RunResult:
    from . import rig as rig_mod
    name = "sim" + (f":{scenario}" if scenario else "") + \
        ("".join(f"+{f}" for f in faults))
    with rig_mod.Rig(_rig_args(workdir, scenario, faults, args.seed)) as rig:
        inst = rig.instances[0]
        env = _envelope_from_args(args, inst.sim.cfg.lat, inst.sim.cfg.lon)
        camp = Campaign(Node(inst.agent_base), env, name=name, kind="sim",
                        truth=inst.sim.base_url, alpaca=("127.0.0.1", inst.sim.port),
                        probes=True, pointings=args.pointings,
                        exposure_s=args.exposure, log_tail=lambda: inst.tail_log(80))
        return camp.run()


class OmniSimNode:
    """A NodeAgent pointed at an ASCOM Alpaca Simulators (OmniSim) server."""

    def __init__(self, workdir: Path, host: str, port: int):
        self.workdir, self.host, self.port = workdir, host, port
        self.proc: Optional[subprocess.Popen] = None
        self.node_port = 0

    def __enter__(self):
        import requests
        from . import rig as rig_mod
        self.workdir.mkdir(parents=True, exist_ok=True)
        url = f"http://{self.host}:{self.port}/api/v1/telescope/0"
        q = {"ClientID": 4242, "ClientTransactionID": 1}
        self.lat = float(requests.get(url + "/sitelatitude", params=q, timeout=10).json()["Value"])
        self.lon = float(requests.get(url + "/sitelongitude", params=q, timeout=10).json()["Value"])
        cfg = rig_mod.node_config(
            sim_host=self.host, sim_port=self.port, lat=self.lat, lon=self.lon,
            elevation=0.0, profile="refractor_80", solver_path="",
            comparison_file="", n=0, base=rig_mod._base_config())
        cfg["observatory"]["name"] = "OmniSim"
        rig_mod._write_yaml(self.workdir / "config.yaml", cfg)
        self.node_port = rig_mod.free_port()
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        self._log = open(self.workdir / "node.out", "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "src.main_service", "--data-dir", str(self.workdir),
             "--port", str(self.node_port), "--no-browser"],
            cwd=str(REPO), env=env, stdin=subprocess.DEVNULL, stdout=self._log,
            stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_for(lambda: requests.get(self.base + "/api/status", timeout=2).ok, 90):
            self.__exit__()
            raise RuntimeError("NodeAgent for OmniSim did not start:\n" + self.tail_log())
        return self

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.node_port}"

    def tail_log(self, lines: int = 80) -> str:
        out = []
        for name in ("node.out", "logs/node_agent.log"):
            try:
                out += [f"--- {name} ---"] + \
                    (self.workdir / name).read_text(errors="replace").splitlines()[-lines:]
            except OSError:
                pass
        return "\n".join(out)

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if getattr(self, "_log", None):
            self._log.close()


def run_omnisim(workdir: Path, hostport: str, args) -> RunResult:
    host, _, port = hostport.rpartition(":")
    with OmniSimNode(workdir, host or "127.0.0.1", int(port)) as om:
        env = _envelope_from_args(args, om.lat, om.lon)
        camp = Campaign(Node(om.base), env, name=f"omnisim:{hostport}", kind="omnisim",
                        alpaca=(om.host, om.port), probes=True,
                        center=False, frame_check=False,
                        pointings=args.pointings, exposure_s=args.exposure,
                        log_tail=lambda: om.tail_log(80))
        return camp.run()


def run_real(base: str, args) -> RunResult:
    """A real telescope, through a NodeAgent someone already connected to it.

    The campaign never connects, discovers or reconnects: the NodeAgent
    must already be connected to one of ``--allow-host``, every command
    re-checks that, and the last-resort Alpaca park goes only there."""
    allowed = set(args.allow_host)
    node = Node(base, allowed_hosts=allowed)
    st = node.status()
    server = st.get("server") or {}
    result = RunResult(target=f"real:{base}", kind="real", started_at=_now())
    try:
        node.check_host()
    except HostNotAllowed as exc:
        result.steps.append(StepResult("allowlist", "refused", 0.0, str(exc)))
        print(f"refusing to run: {exc}")
        return result
    lat, lon = args.lat, args.lon
    if lat is None or lon is None:
        site = node.get("/api/site").json()
        if site.get("latitude") is None or site.get("longitude") is None:
            raise SystemExit("pass --lat/--lon: the node does not know its site")
        lat, lon = float(site["latitude"]), float(site["longitude"])
    env = _envelope_from_args(args, lat, lon, real=True)
    camp = Campaign(node, env, name=f"real:{server.get('address')}", kind="real",
                    alpaca=(server["address"], int(server["port"])), probes=False,
                    pointings=args.pointings, exposure_s=args.exposure,
                    may_connect=False, center=args.center, frame_check=False,
                    arm=SeestarArm(server["address"], allowed, args.seestar_key)
                    if args.seestar_native else None)
    if (reason := env.sun_reason()) is not None:
        camp.result.steps.append(StepResult("sun check", "refused", 0.0, reason))
        print(f"refusing to run: {reason}")
        return camp.result
    return camp.run()


def _envelope_from_args(args, lat: float, lon: float, real: bool = False) -> Envelope:
    return Envelope(
        lat=lat, lon=lon, min_alt_deg=args.min_alt, max_alt_deg=args.max_alt,
        az_min_deg=args.az_min, az_max_deg=args.az_max, max_slew_deg=args.max_slew,
        max_exposure_s=args.max_exposure,
        max_sun_alt_deg=args.max_sun_alt if real else None)


# ── Report ────────────────────────────────────────────────────────────────────

def write_report(results: list, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    data = []
    for r in results:
        d = asdict(r)
        d["ok"] = r.ok
        data.append(d)
    (out / "campaign.json").write_text(json.dumps(data, indent=1, default=str))
    lines = ["# Test campaign", "", f"Run {_now()}.", "",
             "A failed step is TTN misbehaving or missing a fault (a bug to fix); "
             "a device fault is the telescope misbehaving. \"Parked early\" is a "
             "safety stop (envelope breach, unreachable NodeAgent) with no failed step.", "",
             "| Target | Result | Failed steps | Device faults | Emergency parks | Parked at end |",
             "|---|---|---|---|---|---|"]
    for r in results:
        verdict = "pass" if r.ok else "FAIL" if r.failed else "parked early"
        lines.append(f"| {r.target} | {verdict} | "
                     f"{', '.join(s.name for s in r.failed) or '-'} | "
                     f"{', '.join(s.name for s in r.faults) or '-'} | "
                     f"{len(r.emergency_parks)} | {r.parked_at_end} |")
    lines += ["", "Steps skipped because the device is missing: " + ", ".join(
        sorted({f"{r.target}/{s.name}" for r in results for s in r.steps
                if s.status == "skip"})) or "none"]
    for r in results:
        if r.ok and not r.faults:
            continue
        lines += ["", f"## {r.target}", ""]
        for s in r.steps:
            if s.status in ("fail", "refused", "fault"):
                lines.append(f"- **{s.name}** ({s.status}): {s.detail}")
        for b in r.envelope_breaches:
            lines.append(f"- envelope breach at {b['at']}: {b['reason']}")
        for p in r.emergency_parks:
            lines.append(f"- emergency park ({p['reason']}) via {p['via']}: {p['outcome']}")
        if r.alpaca_errors:
            lines += ["", "Simulator's last Alpaca errors:", "```",
                      *(json.dumps(e, default=str) for e in r.alpaca_errors), "```"]
        if r.node_log_tail:
            lines += ["", "<details><summary>NodeAgent log tail</summary>", "", "```",
                      r.node_log_tail[-6000:], "```", "</details>"]
    path = out / "REPORT.md"
    path.write_text("\n".join(lines) + "\n")
    return path


# ── CLI ───────────────────────────────────────────────────────────────────────

def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--matrix", action="store_true",
                    help="also run every simulator scenario (Starfront nights)")
    ap.add_argument("--scenario", action="append", default=[],
                    help="run this simulator scenario (repeatable)")
    ap.add_argument("--fault", action="append", default=[],
                    help="run the simulator with this fault on (repeatable; one run each)")
    ap.add_argument("--no-sim", action="store_true", help="skip the healthy simulator run")
    ap.add_argument("--omnisim", default=None, metavar="HOST:PORT",
                    help="also run against an ASCOM Alpaca Simulators server")
    ap.add_argument("--real", default=None, metavar="NODE_URL",
                    help="run against a NodeAgent connected to a real telescope")
    ap.add_argument("--confirm-real", action="store_true",
                    help="required with --real: the telescope will move")
    ap.add_argument("--allow-host", action="append", default=[], metavar="IP",
                    help="required with --real: the Alpaca host the NodeAgent must "
                         "be connected to (repeatable); nothing is sent otherwise")
    ap.add_argument("--seestar-native", action="store_true",
                    help="(--real) a Seestar: fold its arm with the native scope_park "
                         "(TCP 4700, allowed host only) when the NodeAgent park leaves it "
                         "open, and count the run parked only once the arm reports closed")
    ap.add_argument("--seestar-key", default=None, metavar="PEM",
                    help="(--seestar-native) private key for firmware that signs native "
                         "sessions; the NodeAgent's seestar.rpc_key_path")
    ap.add_argument("--lat", type=float, default=None, help="site latitude (--real)")
    ap.add_argument("--lon", type=float, default=None, help="site longitude, east + (--real)")
    ap.add_argument("--min-alt", type=float, default=30.0)
    ap.add_argument("--max-alt", type=float, default=80.0)
    ap.add_argument("--az-min", type=float, default=0.0)
    ap.add_argument("--az-max", type=float, default=360.0)
    ap.add_argument("--max-slew", type=float, default=90.0, help="degrees per goto")
    ap.add_argument("--max-exposure", type=float, default=10.0)
    ap.add_argument("--max-sun-alt", type=float, default=-12.0, help="(--real)")
    ap.add_argument("--pointings", type=int, default=3)
    ap.add_argument("--center", action="store_true",
                    help="(--real) also plate-solve and center; simulators always do")
    ap.add_argument("--exposure", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="sim_results/campaign")


def run(args) -> int:
    if args.real and not args.confirm_real:
        print("--real moves a real telescope; add --confirm-real", file=sys.stderr)
        return 2
    if args.real and not args.allow_host:
        print("--real needs --allow-host <your telescope's Alpaca IP>", file=sys.stderr)
        return 2
    def _interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _interrupt)
    out = Path(args.out) / datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(tempfile.mkdtemp(prefix="ttn_campaign_"))
    results: list = []
    try:
        if args.real:
            results.append(run_real(args.real, args))
        else:
            from .faults import SCENARIOS
            plan: list = []
            if not args.no_sim:
                plan.append((None, []))
            scenarios = list(args.scenario) + (sorted(SCENARIOS) if args.matrix else [])
            plan += [(s, []) for s in dict.fromkeys(scenarios)]
            plan += [(None, [f]) for f in args.fault]
            for i, (scenario, faults) in enumerate(plan):
                try:
                    results.append(run_sim(root / f"run{i}", scenario, faults, args))
                except RuntimeError as exc:
                    r = RunResult(target=f"sim:{scenario or ''}", kind="sim",
                                  started_at=_now())
                    r.steps.append(StepResult("start rig", "fail", 0.0, str(exc)[:2000]))
                    results.append(r)
            if args.omnisim:
                results.append(run_omnisim(root / "omnisim", args.omnisim, args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
    report = write_report(results, out)
    print(f"\nreport: {report}")
    return 0 if results and all(r.ok for r in results) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sim campaign", description=__doc__.split("\n\n")[0])
    add_arguments(ap)
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
