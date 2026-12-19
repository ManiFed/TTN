#!/usr/bin/env python3
"""
NodeSupervisor — keeps an unattended node observable and observing.

The dashboard process has many long-lived subsystems that historically only
started (or recovered) when a human clicked something in the browser UI.  A
headless service restart at 2 a.m. left the telescope disconnected until a
person intervened.  This supervisor closes those gaps with one periodic loop:

* **Device connection** — when no telescope/camera is connected and a default
  ALPACA server is saved in config, retry the connection with backoff.  If the
  saved host stays unreachable, or answers but isn't the real Seestar (common
  on a LAN full of decoys: NINA on :32330, ASCOM/Alpaca simulators on
  :32323), rediscover ALPACA servers on the LAN, verify each candidate's
  identity, and promote only a confirmed real Seestar.  This makes "power
  blip → service restart → observing resumes" true headless without ever
  reconnecting to a simulator.  ``alpaca.pin_default_server: true`` turns the
  rediscovery off: on a shared LAN (an observatory with other people's
  Seestars) the node only ever retries its saved server.
* **Camera recovery** — the telescope can be up while the camera is not
  (Alpaca 1031 right after power-on).  Retry just the camera, with backoff,
  without disturbing the mount.
* **Image watcher** — re-mount the Seestar SMB share and restart the watcher
  if the watch path vanished (Seestar reboot, stale CIFS mount).
* **Disk health** — emit telemetry when free space is low and prune old
  artifacts (raw FITS, dashboard PNGs, exports) beyond the retention window.
* **Host sleep detection** — a jump between wall-clock and monotonic time
  means the machine slept; that's a critical event for an overnight node.

All hooks are injected callables so the supervisor is testable without a
Flask app or real hardware (see tests/gauntlet/test_supervisor.py).
"""

from __future__ import annotations

import logging
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from alpaca.discovery import is_verified_seestar
from src import telemetry

logger = logging.getLogger("node_supervisor")

# Free-space thresholds (GB)
DISK_WARN_GB = 5.0
DISK_CRIT_GB = 1.0

# Reconnect backoff: 30 s → 60 → 120 → … capped at 10 min
_RECONNECT_BASE_S = 30.0
_RECONNECT_MAX_S = 600.0

# Wall-vs-monotonic divergence beyond this means the host slept
_SLEEP_GAP_S = 90.0

# Telescope unreachable this long after dark is an outage worth a person's
# attention: reported to the cloud once (error severity is forwarded), so the
# morning verdict can say "telescope unreachable" instead of guessing.
UNREACHABLE_ALERT_S = 20 * 60


class NodeSupervisor:
    def __init__(
        self,
        load_config: Callable[[], dict],
        devices_connected: Callable[[], bool],
        connect_default: Callable[[str, int], bool],
        watcher_ok: Callable[[], bool],
        restart_watcher: Callable[[], bool],
        interval_s: float = 30.0,
        discover_servers: Optional[Callable[[], list]] = None,
        persist_default_server: Optional[Callable[[str, int], None]] = None,
        fetch_identity: Optional[Callable[[str, int], dict]] = None,
        is_dark: Optional[Callable[[], bool]] = None,
        camera_ok: Optional[Callable[[], bool]] = None,
        reconnect_camera: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._load_config = load_config
        self._devices_connected = devices_connected
        self._connect_default = connect_default
        self._watcher_ok = watcher_ok
        self._restart_watcher = restart_watcher
        self._interval_s = interval_s
        # Optional: when the saved ALPACA host is unreachable after a DHCP
        # change / power cycle, rediscover on the LAN and try alternatives.
        self._discover_servers = discover_servers
        self._persist_default_server = persist_default_server
        # Optional: probe a live connection's device identity (ALPACA
        # management API DeviceName) so a NINA responder or ASCOM/Alpaca
        # simulator that happens to occupy the saved IP/port is rejected
        # rather than accepted as "reconnected".
        self._fetch_identity = fetch_identity
        # Optional: whether it is observing-dark now. Without it, outages are
        # never escalated (a telescope switched off by day is normal).
        self._is_dark = is_dark
        # Optional: retry a camera that is down while other devices are up.
        self._camera_ok = camera_ok
        self._reconnect_camera = reconnect_camera
        self._camera_backoff_s = _RECONNECT_BASE_S
        self._next_camera_retry_at = 0.0     # monotonic
        self._unreachable_since: Optional[float] = None   # monotonic
        self._unreachable_reported = False

        self.found: list = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._reconnect_backoff_s = _RECONNECT_BASE_S
        self._next_reconnect_at = 0.0        # monotonic
        self._next_watcher_check_at = 0.0    # monotonic
        self._watcher_reported_down = False
        self._next_disk_check_at = 0.0       # monotonic
        self._last_wall = time.time()
        self._last_mono = time.monotonic()
        self._disk_state = "ok"              # ok | warn | crit

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="node-supervisor")
        self._thread.start()
        logger.info("Node supervisor started (interval %.0fs)", self._interval_s)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                # The supervisor is the last line of defence — it must never die.
                logger.error("Supervisor tick failed: %s", exc)
            self._stop.wait(self._interval_s)

    # ── One supervision pass (public for tests) ───────────────────────────────

    def tick(self, now_mono: Optional[float] = None) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        self._check_host_sleep()
        self._track_outage(now)
        self._check_device_connection(now)
        self._check_camera(now)
        self._check_image_watcher(now)
        self._check_disk(now)

    # ── Telescope outage escalation ────────────────────────────────────────────

    def _track_outage(self, now: float) -> None:
        """Escalate a long after-dark telescope outage to the cloud, once.

        Reconnect attempts log a warning each time, but warnings stay on this
        computer. An owner whose Seestar is off, out of Station mode, or wedged
        needs to be told, and only the cloud can tell them.
        """
        try:
            connected = bool(self._devices_connected())
        except Exception:
            connected = False
        if connected:
            if self._unreachable_reported:
                telemetry.event(
                    "telescope_reachable_again", severity="info",
                    detail={"outage_min": int((now - (self._unreachable_since or now)) // 60)})
            self._unreachable_since = None
            self._unreachable_reported = False
            return
        dark = False
        if self._is_dark is not None:
            try:
                dark = bool(self._is_dark())
            except Exception:
                dark = False
        if not dark:
            # Daytime outages don't count, and a new night starts the clock afresh.
            self._unreachable_since = None
            self._unreachable_reported = False
            return
        if self._unreachable_since is None:
            self._unreachable_since = now
            return
        outage = now - self._unreachable_since
        if outage >= UNREACHABLE_ALERT_S and not self._unreachable_reported:
            self._unreachable_reported = True
            cfg = self._load_config() or {}
            default = (cfg.get("alpaca") or {}).get("default_server") or {}
            telemetry.event(
                "telescope_unreachable", severity="error",
                detail={"outage_min": int(outage // 60),
                        "saved_host": str(default.get("address") or ""),
                        "saved_port": int(default.get("port") or 0)})

    # ── Host sleep detection ───────────────────────────────────────────────────

    def _check_host_sleep(self) -> None:
        wall, mono = time.time(), time.monotonic()
        wall_dt = wall - self._last_wall
        mono_dt = mono - self._last_mono
        gap = wall_dt - mono_dt
        self._last_wall, self._last_mono = wall, mono
        if gap > _SLEEP_GAP_S:
            telemetry.event(
                "host_slept", severity="critical",
                detail={"gap_s": round(gap, 1),
                        "hint": "host machine slept or clock jumped — "
                                "check power settings / sleep prevention"})

    def _adopt_only_telescope(self, now: float) -> None:
        """First run: look for telescopes and offer them; never connect.

        `found` is what the setup assistant offers the member to pick from.
        """
        if self._discover_servers is None or now < self._next_reconnect_at:
            return
        self._next_reconnect_at = now + _RECONNECT_BASE_S
        try:
            self.found = [e for e in (self._discover_servers() or [])
                          if e.get("address") and e.get("port")]
        except Exception as exc:
            logger.warning("Supervisor: first-run discovery raised: %s", exc)
            return
        # Never connect on our own. Discovery is a LAN broadcast and also finds
        # other people's telescopes (a neighbour's, a school's), so being the
        # only one that answered proves nothing about whose it is. A person
        # picks, via the setup assistant or the setup tools; only that choice
        # is saved as default_server.

    # ── Device connection ──────────────────────────────────────────────────────

    def _check_device_connection(self, now: float) -> None:
        if self._devices_connected():
            self._reconnect_backoff_s = _RECONNECT_BASE_S
            return
        if now < self._next_reconnect_at:
            return

        cfg = self._load_config()
        default = (cfg.get("alpaca") or {}).get("default_server") or {}
        host = str(default.get("address") or "")
        port = int(default.get("port") or 0)
        if not host or not port:
            self._adopt_only_telescope(now)
            return

        self._next_reconnect_at = now + self._reconnect_backoff_s
        self._reconnect_backoff_s = min(
            self._reconnect_backoff_s * 2, _RECONNECT_MAX_S)

        logger.info("Supervisor: devices disconnected — trying saved server %s:%d",
                    host, port)
        try:
            ok = self._connect_default(host, port)
        except Exception as exc:
            ok = False
            logger.warning("Supervisor: reconnect raised: %s", exc)

        if ok:
            identity_ok, seen_name = self._verify_identity(host, port)
            if not identity_ok:
                logger.warning(
                    "Supervisor: saved server %s:%d answered but identified as "
                    "'%s' — not a verified Seestar (NINA/simulator?); rejecting "
                    "and rescanning the LAN",
                    host, port, seen_name or "(unknown)")
                ok = False

        used_host, used_port = host, port
        pinned = bool((cfg.get("alpaca") or {}).get("pin_default_server"))
        if not ok and pinned:
            logger.warning(
                "Supervisor: saved server %s:%d is pinned — not rescanning the "
                "LAN; retrying it in %d s", host, port,
                int(self._reconnect_backoff_s))
        if not ok and not pinned and self._discover_servers is not None:
            try:
                found = self._discover_servers() or []
            except Exception as exc:
                found = []
                logger.warning("Supervisor: rediscovery raised: %s", exc)
            want_serial = str(
                (cfg.get("observatory") or {}).get("telescope_serial") or ""
            ).strip().lower()
            # Exact serial matches are tried before anything else, so a
            # blank-serial device can never win ahead of the right scope.
            found = sorted(
                found,
                key=lambda e: 0 if want_serial and str(
                    e.get("serial") or "").strip().lower() == want_serial else 1)
            # Offer the verified telescopes to the setup assistant: the saved
            # address just failed, so the member may need to pick the scope on
            # its new address if automatic reconnection does not take over.
            self.found = [
                e for e in found
                if str(e.get("address") or "") and e.get("port")
                and (is_verified_seestar(str(e.get("device_name") or ""))
                     or (want_serial and str(e.get("serial") or "").strip().lower()
                         == want_serial))
            ]
            # A blank serial proves nothing about *which* Seestar answered
            # (the name is shared by every unit), so only fall back to it when
            # it is unambiguous: exactly one verified blank-serial candidate.
            blank_candidates = [
                e for e in found
                if not str(e.get("serial") or "").strip()
                and is_verified_seestar(str(e.get("device_name") or ""))]
            for entry in found:
                alt_host = str(entry.get("address") or "")
                alt_port = int(entry.get("port") or 0)
                if not alt_host or not alt_port:
                    continue
                if alt_host == host and alt_port == port:
                    continue
                device_name = str(entry.get("device_name") or "")
                got_serial = str(entry.get("serial") or "").strip().lower()
                # Issue #204: a scope that reports a blank serial can't be
                # compared, so a stale saved serial must not veto it — fall
                # back to the name check instead.
                if want_serial and not got_serial:
                    logger.warning(
                        "Supervisor: discovered %s:%d reports no serial (saved "
                        "serial %s) — falling back to the name check",
                        alt_host, alt_port, want_serial)
                    if not is_verified_seestar(device_name):
                        logger.info(
                            "Supervisor: skipping discovered %s:%d — not a "
                            "verified Seestar (identified as '%s')",
                            alt_host, alt_port, device_name or "(unknown)")
                        continue
                    if len(blank_candidates) != 1:
                        logger.info(
                            "Supervisor: skipping blank-serial %s:%d — %d "
                            "blank-serial Seestars found, cannot tell which "
                            "is ours", alt_host, alt_port, len(blank_candidates))
                        continue
                elif want_serial:
                    # A known serial (UniqueID) is the strongest identifier —
                    # trust an exact match even if the device name wasn't
                    # returned, but never trust a mismatch.
                    if got_serial != want_serial:
                        logger.info(
                            "Supervisor: skipping discovered %s:%d serial %s "
                            "(want %s)",
                            alt_host, alt_port, got_serial or "(none)",
                            want_serial)
                        continue
                elif not is_verified_seestar(device_name):
                    # No saved serial to key off yet (e.g. first reconnect
                    # after install) — do not blindly accept the first LAN
                    # responder. Reject NINA/ASCOM/Alpaca simulators and
                    # anything that isn't positively identified as a Seestar.
                    logger.info(
                        "Supervisor: skipping discovered %s:%d — not a "
                        "verified Seestar (identified as '%s')",
                        alt_host, alt_port, device_name or "(unknown)")
                    continue
                logger.info(
                    "Supervisor: saved server unreachable — trying discovered %s:%d",
                    alt_host, alt_port)
                try:
                    candidate_ok = self._connect_default(alt_host, alt_port)
                except Exception as exc:
                    candidate_ok = False
                    logger.warning("Supervisor: rediscovered reconnect raised: %s", exc)
                if candidate_ok:
                    identity_ok, seen_name = self._verify_identity(
                        alt_host, alt_port, device_name)
                    if not identity_ok:
                        logger.warning(
                            "Supervisor: discovered %s:%d connected but "
                            "identified as '%s' — not a verified Seestar; "
                            "rejecting", alt_host, alt_port, seen_name or "(unknown)")
                        candidate_ok = False
                ok = candidate_ok
                if ok:
                    used_host, used_port = alt_host, alt_port
                    if self._persist_default_server is not None:
                        try:
                            self._persist_default_server(alt_host, alt_port)
                        except Exception as exc:
                            logger.warning(
                                "Supervisor: could not persist rediscovered server: %s",
                                exc)
                    break

        if ok:
            self.found = []
            # Backoff resets only once a later tick sees the telescope healthy,
            # so a half-successful reconnect cannot loop every 30 s.
            telemetry.event("device_reconnected", severity="info",
                            detail={"host": used_host, "port": used_port})
        else:
            telemetry.event(
                "device_connect_failed", severity="warning",
                detail={"host": host, "port": port,
                        "retry_in_s": int(self._reconnect_backoff_s)})

    def _verify_identity(self, host: str, port: int,
                          known_name: str = "") -> tuple[bool, str]:
        """Confirm *host:port* is a real Seestar, not a NINA/Alpaca decoy.

        If no ``fetch_identity`` hook was wired in, verification is skipped
        (backward compatible — a caller that doesn't care about identity
        just gets the old reachability-only behaviour). A probe that raises
        (network hiccup while calling the management API right after a
        successful ALPACA connect) fails open rather than flapping a
        genuinely-fine reconnect; a probe that succeeds but names something
        else — or nothing — fails closed.
        """
        if self._fetch_identity is None:
            return True, known_name
        try:
            info = self._fetch_identity(host, port) or {}
        except Exception as exc:
            logger.warning(
                "Supervisor: identity probe raised for %s:%d: %s", host, port, exc)
            return True, known_name
        name = str(info.get("device_name") or known_name or "")
        return is_verified_seestar(name), name

    # ── Camera recovery ────────────────────────────────────────────────────────

    def _check_camera(self, now: float) -> None:
        if self._camera_ok is None or self._reconnect_camera is None:
            return
        # With nothing connected at all, the full reconnect above owns recovery.
        if not self._devices_connected() or self._camera_ok():
            self._camera_backoff_s = _RECONNECT_BASE_S
            self._next_camera_retry_at = 0.0
            return
        if now < self._next_camera_retry_at:
            return
        self._next_camera_retry_at = now + self._camera_backoff_s
        self._camera_backoff_s = min(self._camera_backoff_s * 2, _RECONNECT_MAX_S)
        try:
            ok = self._reconnect_camera()
        except Exception as exc:
            ok = False
            logger.warning("Supervisor: camera reconnect raised: %s", exc)
        if ok:
            telemetry.event("camera_reconnected", severity="info", detail={})
        else:
            logger.warning("Supervisor: camera still down")

    # ── Image watcher ──────────────────────────────────────────────────────────

    def _check_image_watcher(self, now: float) -> None:
        if now < self._next_watcher_check_at:
            return
        self._next_watcher_check_at = now + 120.0
        cfg = self._load_config()
        if not (cfg.get("image_watcher") or {}).get("enabled", False):
            return
        if self._watcher_ok():
            self._watcher_reported_down = False
            return
        logger.warning("Supervisor: image watcher unhealthy — restarting")
        try:
            ok = self._restart_watcher()
        except Exception as exc:
            ok = False
            logger.warning("Supervisor: watcher restart raised: %s", exc)
        # A telescope that is switched off stays down for days. Report the
        # outage once; repeating it opens "repeated errors" incidents that
        # bury real ones.
        if not ok and self._watcher_reported_down:
            return
        self._watcher_reported_down = not ok
        telemetry.event(
            "image_watcher_restarted" if ok else "image_watcher_down",
            severity="info" if ok else "error",
            detail={"watch_path": (cfg.get("image_watcher") or {}).get("watch_path", "")})

    # ── Disk health & retention ────────────────────────────────────────────────

    def _check_disk(self, now: float) -> None:
        if now < self._next_disk_check_at:
            return
        self._next_disk_check_at = now + 3600.0

        free = telemetry.disk_free_gb(".")
        if free is not None:
            state = ("crit" if free < DISK_CRIT_GB
                     else "warn" if free < DISK_WARN_GB else "ok")
            if state != "ok" and state != self._disk_state:
                telemetry.event(
                    "disk_low", severity="critical" if state == "crit" else "warning",
                    detail={"free_gb": free})
            self._disk_state = state

        cfg = self._load_config()
        retention_days = float(
            (cfg.get("storage") or {}).get("retention_days", 14))
        if retention_days <= 0:
            return
        pruned = prune_old_files(retention_days=retention_days)
        if pruned:
            telemetry.event("retention_pruned", severity="info",
                            detail={"files": pruned,
                                    "retention_days": retention_days})


# Directories that accumulate per-frame artifacts on an unattended node.
_PRUNE_DIRS = (
    Path("data") / "fits",
    Path("data") / "images",
    Path("fits_export"),
    Path("aavso_submissions"),
)


def prune_old_files(retention_days: float, dirs=_PRUNE_DIRS,
                    now: Optional[float] = None) -> int:
    """Delete regular files older than the retention window. Returns count."""
    cutoff = (now or time.time()) - retention_days * 86400.0
    protected = _pending_science_files()
    if protected is None:
        # Cannot tell which frames are still waiting to upload. Deleting
        # blind could destroy unsent science, so skip this sweep.
        logger.warning("Retention sweep skipped: outbox unreadable")
        return 0
    removed = 0
    for d in dirs:
        try:
            if not d.is_dir():
                continue
            for f in d.iterdir():
                try:
                    if (f.is_file() and f.resolve() not in protected
                            and f.stat().st_mtime < cutoff):
                        f.unlink()
                        removed += 1
                except OSError:
                    continue
        except OSError:
            continue
    if removed:
        logger.info("Retention sweep removed %d file(s) older than %.0f days",
                    removed, retention_days)
    return removed


def _pending_science_files(
        path: Path = Path("data") / "node_outbox.db") -> Optional[set[Path]]:
    """Raw FITS referenced by unacknowledged SQLite payloads are never pruned.

    Returns None when the outbox exists but cannot be read, so the caller
    can refuse to delete anything rather than treat "unknown" as "nothing".
    """
    if not path.exists():
        return set()
    out: set[Path] = set()
    try:
        conn = sqlite3.connect(str(path), timeout=2)
        try:
            rows = conn.execute(
                "SELECT payload FROM outbox WHERE priority>=90").fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    for (raw,) in rows:
        try:
            payload = json.loads(raw)
            candidate = payload.get("_raw_fits_path")
            if not candidate and isinstance(payload.get("frame"), dict):
                candidate = payload["frame"].get("_raw_fits_path")
            if candidate:
                out.add(Path(candidate).resolve())
        except Exception:
            continue    # one bad row must not unprotect the others
    return out
