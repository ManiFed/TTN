"""One driver at a time: the NodeAgent's control lock.

Two agents can share one telescope over a night (say one tests from dusk to
midnight and another from midnight to dawn). Without a lock, both can send a
slew or an exposure at the same moment and each one's run quietly ruins the
other's. This module decides, for each request to the local API, whether the
caller may drive the scope right now.

A client names itself with the ``X-Telescope-Client`` header (the MCP server
sends ``TELESCOPE_MCP_CLIENT_ID``). The rules:

* Reading is always allowed. A status poll from the holder also renews the
  lock, so an agent that is waiting on a long run keeps it.
* A request that changes something takes the lock if it is free and the
  caller named itself, and renews it if the caller already holds it.
* A request that changes something while another client holds the lock is
  refused with HTTP 423 and a message that says who holds it and when it
  runs out. Nothing reaches the hardware.
* Stopping is never refused: park, abort, close the arm, stand down and the
  cancel routes stay open to everyone, because a lock must never keep
  someone from making the scope safe.
* The lock runs out by itself ``ttl_s`` seconds after its holder was last
  heard from, so a crashed agent cannot keep the scope forever. The holder
  can release it, and a person can break it with ``force``.

A caller that does not name itself (the desktop app, curl, an older MCP
server) is never given the lock, but it can still drive while nobody holds
it, exactly as before. While somebody holds it, it is refused like anyone
else.

The lock lives in memory: a NodeAgent restart frees it.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

#: Header a client uses to name itself.
CLIENT_HEADER = "X-Telescope-Client"

DEFAULT_TTL_S = 600.0
MIN_TTL_S = 5.0
MAX_TTL_S = 4 * 3600.0

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Routes that make the scope safe or stop work. Open to everyone, always.
SAFETY_ROUTES = frozenset({
    ("POST", "/api/telescope/park"),
    ("POST", "/api/camera/abort"),
    ("POST", "/api/arm/close"),
    ("POST", "/api/standdown"),
    ("DELETE", "/api/schedule/abort"),
    ("DELETE", "/api/stack/start"),
    ("DELETE", "/api/center/run"),
    ("DELETE", "/api/focus/auto"),
    ("DELETE", "/api/safety/horizon-scan"),
})

#: The lock's own routes handle their own rules.
LOCK_ROUTE_PREFIX = "/api/control"

_CLIENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+ -]{0,63}$")


INVALID_CLIENT_MESSAGE = (
    f"{CLIENT_HEADER} must be 1 to 64 letters, digits or ._:@+- "
    "and spaces, starting with a letter or digit.")


class InvalidClient(ValueError):
    """The client name in the header is not usable."""


def normalise_client(value: Optional[str]) -> str:
    """Return the client name, "" for none, or raise InvalidClient."""
    name = str(value or "").strip()
    if not name:
        return ""
    if not _CLIENT_RE.match(name):
        raise InvalidClient(INVALID_CLIENT_MESSAGE)
    return name


def clamp_ttl(value, default: float = DEFAULT_TTL_S) -> float:
    try:
        ttl = float(value) if value is not None else float(default)
    except (TypeError, ValueError):
        ttl = float(default)
    if ttl != ttl:  # NaN
        ttl = float(default)
    return max(MIN_TTL_S, min(MAX_TTL_S, ttl))


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clock_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M UTC")


def _duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 90:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


class ControlLock:
    """The lock itself. Thread-safe; time sources are injectable for tests."""

    def __init__(self, *, ttl_s: float = DEFAULT_TTL_S,
                 monotonic: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self.default_ttl_s = clamp_ttl(ttl_s)
        #: Off means every request goes through, as before the lock existed.
        self.enabled = True
        self._monotonic = monotonic
        self._wall = wall
        self._mutex = threading.Lock()
        self._holder: Optional[dict] = None
        self._last_event: Optional[dict] = None

    # ── internals (call with _mutex held) ─────────────────────────────────
    def _expire_locked(self) -> None:
        h = self._holder
        if h is not None and self._monotonic() >= h["expires_mono"]:
            logger.warning("Control lock held by '%s' ran out after %s without a "
                           "request from it", h["client"], _duration(h["ttl_s"]))
            self._last_event = {"event": "expired", "client": h["client"],
                                "at": _iso(self._wall())}
            self._holder = None

    def _renew_locked(self) -> None:
        h = self._holder
        now_m, now_w = self._monotonic(), self._wall()
        h["last_seen_mono"], h["last_seen_wall"] = now_m, now_w
        h["expires_mono"] = now_m + h["ttl_s"]
        h["expires_wall"] = now_w + h["ttl_s"]

    def _take_locked(self, client: str, label: str, ttl_s: float, how: str) -> None:
        now_m, now_w = self._monotonic(), self._wall()
        self._holder = {
            "client": client, "label": label[:120], "ttl_s": ttl_s,
            "since_wall": now_w, "how": how,
            "last_seen_mono": now_m, "last_seen_wall": now_w,
            "expires_mono": now_m + ttl_s, "expires_wall": now_w + ttl_s,
        }
        logger.info("Control lock taken by '%s' (%s, runs out %s after its "
                    "last request)", client, how, _duration(ttl_s))
        self._last_event = {"event": "taken", "client": client, "how": how,
                            "at": _iso(now_w)}

    def _snapshot_locked(self, client: str = "") -> dict:
        h = self._holder
        if h is None:
            out = {"held": False, "holder": None, "default_ttl_s": self.default_ttl_s}
        else:
            out = {
                "held": True,
                "holder": h["client"],
                "label": h["label"] or None,
                "since": _iso(h["since_wall"]),
                "last_seen": _iso(h["last_seen_wall"]),
                "expires_at": _iso(h["expires_wall"]),
                "expires_in_s": round(max(0.0, h["expires_mono"] - self._monotonic()), 1),
                "ttl_s": h["ttl_s"],
                "taken_by": h["how"],
                "default_ttl_s": self.default_ttl_s,
            }
        out["enabled"] = self.enabled
        out["you"] = client or None
        out["you_hold_it"] = bool(h is not None and client and h["client"] == client)
        if self._last_event:
            out["last_event"] = dict(self._last_event)
        return out

    def _refusal_locked(self, client: str, action: str) -> dict:
        h = self._holder
        who = f"'{h['client']}'" + (f" ({h['label']})" if h["label"] else "")
        left = max(0.0, h["expires_mono"] - self._monotonic())
        message = (
            f"Refused: {action} would drive the telescope, and {who} is "
            f"driving it (since {_clock_time(h['since_wall'])}). Its control "
            f"lock runs out in {_duration(left)} unless it keeps working, and "
            f"it can release it sooner. Reading status still works. "
            f"Nothing was sent to the telescope.")
        if not client:
            message += (f" This request did not name its client; set "
                        f"{CLIENT_HEADER} (TELESCOPE_MCP_CLIENT_ID for the MCP "
                        f"server) so the lock can tell agents apart.")
        message += (" A person at the telescope can take over with "
                    "POST /api/control/release and force=true.")
        return {"error": message, "code": "control_locked",
                "control_lock": self._snapshot_locked(client)}

    # ── public API ────────────────────────────────────────────────────────
    def configure(self, settings: Optional[dict]) -> None:
        """Apply the ``control_lock`` block of config.yaml."""
        settings = settings if isinstance(settings, dict) else {}
        self.enabled = bool(settings.get("enabled", True))
        self.default_ttl_s = clamp_ttl(settings.get("ttl_s"), DEFAULT_TTL_S)

    def reset(self) -> None:
        """Forget the holder and the last event, as a fresh start would.

        The lock lives for the whole NodeAgent process, so tests that share
        one process call this to start each test from a free scope.
        """
        with self._mutex:
            self._holder = None
            self._last_event = None

    def status(self, client: str = "") -> dict:
        with self._mutex:
            self._expire_locked()
            return self._snapshot_locked(client)

    def holder(self) -> Optional[str]:
        with self._mutex:
            self._expire_locked()
            return self._holder["client"] if self._holder else None

    def acquire(self, client: str, *, label: str = "",
                ttl_s=None) -> tuple[bool, dict]:
        """Take (or renew) the lock for ``client``. Returns (ok, body)."""
        if not client:
            return False, {"error": f"Name this client with the {CLIENT_HEADER} "
                                    "header before taking the control lock.",
                           "code": "client_required"}
        ttl = clamp_ttl(ttl_s, self.default_ttl_s)
        with self._mutex:
            self._expire_locked()
            h = self._holder
            if h is not None and h["client"] != client:
                return False, self._refusal_locked(client, "taking the control lock")
            if h is None:
                self._take_locked(client, label, ttl, "acquire")
            else:
                h["ttl_s"] = ttl
                if label:
                    h["label"] = label[:120]
                self._renew_locked()
            return True, {"ok": True, "control_lock": self._snapshot_locked(client)}

    def release(self, client: str, *, force: bool = False,
                reason: str = "") -> tuple[bool, dict]:
        with self._mutex:
            self._expire_locked()
            h = self._holder
            if h is None:
                return True, {"ok": True, "released": False,
                              "control_lock": self._snapshot_locked(client)}
            if h["client"] != client and not force:
                body = self._refusal_locked(client, "releasing the control lock")
                body["error"] = (
                    f"Only '{h['client']}' can release the control lock it holds. "
                    "A person at the telescope can break it with force=true.")
                return False, body
            previous = h["client"]
            self._holder = None
            event = "forced" if (force and previous != client) else "released"
            self._last_event = {"event": event, "client": previous,
                                "by": client or None, "reason": reason[:200] or None,
                                "at": _iso(self._wall())}
            if event == "forced":
                logger.warning("Control lock held by '%s' broken by %s: %s",
                               previous, client or "an unnamed client",
                               reason or "no reason given")
            else:
                logger.info("Control lock released by '%s'", previous)
            return True, {"ok": True, "released": True, "previous_holder": previous,
                          "control_lock": self._snapshot_locked(client)}

    def check(self, method: str, path: str, client: str) -> Optional[dict]:
        """Gate one request. None means go ahead; a dict is the 423 body."""
        method = (method or "GET").upper()
        path = path.rstrip("/") or "/"
        lock_route = (path == LOCK_ROUTE_PREFIX
                      or path.startswith(LOCK_ROUTE_PREFIX + "/"))
        if not self.enabled:
            return None
        with self._mutex:
            self._expire_locked()
            h = self._holder
            mine = h is not None and bool(client) and h["client"] == client
            if mine:
                # Every request from the holder keeps its lock alive,
                # including polls of /api/control itself.
                self._renew_locked()
            if lock_route:
                # The lock's own routes are never refused; the handlers
                # decide what acquire and release may do.
                return None
            if method in READ_METHODS:
                return None
            if (method, path) in SAFETY_ROUTES:
                if h is not None and not mine:
                    logger.warning("%s %s from %s while '%s' holds the control "
                                   "lock: allowed, it is a stop", method, path,
                                   client or "an unnamed client", h["client"])
                return None
            if h is None:
                if client:
                    self._take_locked(client, "", self.default_ttl_s,
                                      f"{method} {path}")
                return None
            if mine:
                return None
            return self._refusal_locked(client, f"{method} {path}")
