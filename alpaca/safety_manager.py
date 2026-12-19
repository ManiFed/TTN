"""
SafetyManager — protective watchdog for the Seestar telescope.

Responsibilities
----------------
* Periodic heartbeat to verify the telescope is still reachable.
* Retry / reconnect logic for transient connection dropouts.
* Auto-park when the telescope is unreachable beyond a configurable timeout.
* Auto-park at dawn and at evening twilight, labelled for the sun's trend.
* Report ``parked`` from the mount's own ``atpark`` state.
* Between astronomical and civil twilight, stays open but restricts targets
  to bright ones only (see is_target_safe()) rather than parking outright.
* Graceful shutdown on SIGTERM and SIGINT — parks before exiting.
* is_safe() / status() API so other modules can gate operations on safety.

Usage (from main / dashboard)
------------------------------
    mgr = SafetyManager(config=cfg, on_unsafe=abort_callback)
    mgr.start()                          # call from main thread
    ...
    mgr.attach_telescope(tel)            # after the device connects
    ...
    mgr.stop()                           # on application exit
"""

import logging
import math
import signal
import sys
import threading
import time
from typing import Callable, Optional

from alpaca.client import NOT_IMPLEMENTED
from alpaca.telescope import PARK_TRACKING_STOPPED

logger = logging.getLogger(__name__)

_DAWN_ELEVATIONS = {
    "astronomical": -18.0,
    "nautical":     -12.0,
    "civil":         -6.0,
}

# Reasons written by the sun watchdog. Both forms must keep the latch-clearing
# paths working, whichever one was recorded when the stop hit (issue #273).
_TWILIGHT_STOP_PREFIXES = ("dawn", "twilight")


def is_twilight_stop_reason(reason: str) -> bool:
    """True when a safety-stop reason came from the sun/twilight watchdog.

    The morning form is ``"dawn — sun …"``; the evening form is
    ``"twilight (evening) — sun …"`` (issue #273).
    """
    return str(reason or "").startswith(_TWILIGHT_STOP_PREFIXES)


def _sun_is_setting(lat_deg: float, lon_deg: float, utc_unix: float,
                    lookahead_s: float = 900.0) -> bool:
    """True when the sun will be lower in ``lookahead_s`` seconds (evening).

    A 15-minute lookahead keeps a noisy sample from flipping the label; near
    the poles, where 15 minutes barely moves the sun, a one-hour comparison
    is used instead.
    """
    now_el   = _solar_elevation(lat_deg, lon_deg, utc_unix)
    later_el = _solar_elevation(lat_deg, lon_deg, utc_unix + lookahead_s)
    if abs(later_el - now_el) < 0.01:
        later_el = _solar_elevation(lat_deg, lon_deg, utc_unix + 3600.0)
    return later_el < now_el


# ── Solar-position math ────────────────────────────────────────────────────────

def _solar_elevation(lat_deg: float, lon_deg: float, utc_unix: float) -> float:
    """
    Solar elevation angle in degrees at the given WGS-84 position and UTC time.
    Uses the NOAA algorithm; accuracy ≈ ±0.3° for dates 2000–2050.
    """
    JD = utc_unix / 86400.0 + 2440587.5          # Julian Day Number
    T  = (JD - 2451545.0) / 36525.0              # Julian centuries from J2000.0

    L0    = (280.46646 + 36000.76983 * T) % 360.0
    M     = math.radians((357.52911 + 35999.05029 * T - 0.0001537 * T * T) % 360.0)
    C     = ((1.914602 - 0.004817 * T - 0.000014 * T * T) * math.sin(M)
             + (0.019993 - 0.000101 * T) * math.sin(2 * M)
             + 0.000289 * math.sin(3 * M))
    omega = math.radians(125.04 - 1934.136 * T)
    lam   = math.radians(L0 + C - 0.00569 - 0.00478 * math.sin(omega))

    eps_deg = (23.0 + 26.0 / 60.0 + 21.448 / 3600.0
               - (46.8150 * T + 0.00059 * T * T - 0.001813 * T * T * T) / 3600.0)
    eps   = math.radians(eps_deg + 0.00256 * math.cos(omega))

    dec   = math.asin(math.sin(eps) * math.sin(lam))
    ra    = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))

    GMST  = (280.46061837 + 360.98564736629 * (JD - 2451545.0)
             + 0.000387933 * T * T - T * T * T / 38710000.0) % 360.0
    HA    = math.radians(GMST + lon_deg) - ra

    lat   = math.radians(lat_deg)
    sin_alt = (math.sin(lat) * math.sin(dec)
               + math.cos(lat) * math.cos(dec) * math.cos(HA))
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))


# ── SafetyManager ─────────────────────────────────────────────────────────────

# A shutdown signal waits for an in-flight park to finish. Telescope.park()
# can spend up to 180 s on the Park request and another 180 s polling atpark,
# plus a disconnect, so the wait must cover the whole operation.
_PARK_WAIT_S = 180.0 + 180.0 + 30.0

class SafetyManager:
    """
    Watchdog that monitors telescope connectivity and environmental conditions,
    parking the mount whenever the system should be stowed.

    Parameters
    ----------
    telescope : Telescope | None
        Device object.  Pass None here and call attach_telescope() later once
        the connection is established.
    config : dict
        Top-level application config dict (loaded from config.yaml).
        Reads the ``safety`` sub-key; all sub-keys have safe defaults.
    on_unsafe : callable | None
        Zero-argument callback invoked the first time the system becomes unsafe
        (e.g. to abort a running sequence).  Called before the park command.
    """

    def __init__(
        self,
        telescope=None,
        config: Optional[dict] = None,
        on_unsafe: Optional[Callable[[], None]] = None,
    ):
        cfg = (config or {}).get("safety", {})
        obs = cfg.get("observer", {})

        self._tel       = telescope
        self._on_unsafe = on_unsafe

        self._enabled              : bool  = cfg.get("enabled", True)
        self._disconnect_timeout   : float = float(cfg.get("disconnect_timeout", 600))
        self._heartbeat_interval   : float = float(cfg.get("heartbeat_interval", 30))
        self._heartbeat_timeout    : float = float(cfg.get("heartbeat_timeout", 5))
        self._reconnect_attempts   : int   = int(cfg.get("reconnect_attempts", 3))
        self._reconnect_delay      : float = float(cfg.get("reconnect_delay", 10))
        self._park_at_dawn         : bool  = cfg.get("park_at_dawn", True)
        self._dawn_elevation       : float = _DAWN_ELEVATIONS.get(
            cfg.get("dawn_type", "astronomical"), -18.0
        )
        # Hard park boundary — above this the sky is too bright for any
        # observation. Between _dawn_elevation and this, we're in twilight:
        # stay open but restrict to bright targets (see is_target_safe()).
        self._twilight_park_type   : str   = cfg.get("twilight_park_type", "civil")
        self._twilight_park_elevation: float = _DAWN_ELEVATIONS.get(
            self._twilight_park_type, -6.0
        )
        self._twilight_bright_mag_limit: float = float(
            cfg.get("twilight_bright_mag_limit", 3.0)
        )
        self._lat                  : float = float(obs.get("latitude", 0.0))
        self._lon                  : float = float(obs.get("longitude", 0.0))

        # Horizon mask — list of (alt_deg, az_deg) knots, one per 30° spoke.
        # Interpolated linearly between knots to get min_alt(az).
        # Empty list = no mask (all pointings allowed).
        raw_mask = cfg.get("horizon_mask", [])
        self._horizon_mask: list[tuple[float, float]] = [
            (float(p[0]), float(p[1])) for p in raw_mask
        ] if raw_mask else []

        self._lock           = threading.Lock()
        self._park_condition = threading.Condition(self._lock)
        self._park_in_flight_count = 0
        self._park_owner_threads: frozenset = frozenset()  # idents running _emergency_park
        self._exit_after_park = False  # a nested signal deferred to the park
        self._park_refresh_pending = None
        self._stop_event     = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Signal-handler bookkeeping (main-thread only)
        self._orig_sigint  = None
        self._orig_sigterm = None

        # Admin dry-run testing mode: ignore actual sun position so a full
        # night run (real slews, real exposures) can be exercised in
        # daylight. Set remotely by CloudCommunicator from the cloud's
        # nodes.dry_run_until (see cloud/registry.py::dry_run_active) —
        # never enabled locally by default.
        self._dry_run           : bool            = False

        # Mutable safety state — always access under self._lock
        self._safe             : bool            = True
        # ``_parked`` mirrors the mount's own ``atpark`` (last known state).
        # ``_park_latched`` remembers that an emergency park was already
        # commanded, so repeated triggers stay idempotent even when the driver
        # can only stop tracking and the mount never reports atpark true.
        self._parked           : bool            = False
        self._park_latched     : bool            = False
        # Outcome of this episode's emergency park: "parked", "tracking_stopped"
        # (driver has no Park), "failed", or None before any park (#273).
        self._park_result      : Optional[str]   = None
        # Invalidates a mount-state read if a park or telescope swap overtakes it.
        self._park_generation  : int             = 0
        # Safety episode: bumped when a stop is reset, recovered or the
        # telescope is re-attached, but NOT by normal park completion.
        self._safety_episode   : int             = 0
        self._reason           : str             = ""
        self._twilight          : bool            = False
        self._heartbeat_ok     : bool            = True
        self._last_heartbeat   : Optional[float] = None   # UTC epoch
        self._disconnect_since : Optional[float] = None   # monotonic
        self._telescope_attached_at : Optional[float] = None  # monotonic

    # ── Public API ─────────────────────────────────────────────────────────────

    def set_observer(self, lat: float, lon: float) -> None:
        """Update the observer location the running manager uses for dawn/
        twilight calculations, without a restart -- for a portable node that
        just started a session at a new site. Config-file persistence is the
        caller's responsibility; this only updates the live instance."""
        with self._lock:
            self._lat = float(lat)
            self._lon = float(lon)

    def set_dry_run(self, enabled: bool) -> None:
        """Enable/disable admin dry-run testing mode.

        While enabled, the dawn/twilight watchdog (_run_dawn_check) is
        skipped entirely — the system is treated as fully dark regardless of
        actual sun position, so a full night run can be exercised in
        daylight. This does NOT touch is_pointing_safe() (the horizon mask)
        or the disconnect watchdog — those still apply.
        """
        with self._lock:
            was_enabled = self._dry_run
            self._dry_run = bool(enabled)
            if enabled and not was_enabled:
                self._twilight = False
        if enabled != was_enabled:
            logger.warning("SafetyManager: dry-run testing mode %s",
                           "ENABLED — ignoring sun position" if enabled else "disabled")

    def set_horizon_mask(self, mask: list) -> None:
        """Update the running manager's horizon mask -- e.g. after an
        automatic re-scan at a new site. Config-file persistence is the
        caller's responsibility; this only updates the live instance."""
        with self._lock:
            self._horizon_mask = [(float(p[0]), float(p[1])) for p in mask]

    def attach_telescope(self, telescope) -> None:
        """Swap in a (re)connected telescope object and reset the disconnect timer.

        Attaching a live telescope also clears any latched unsafe/parked state
        from a previous emergency park.  Without this the manager stays unsafe
        forever after the first trip (e.g. a transient disconnect or Ctrl+C),
        and every subsequent slew is rejected even on a healthy scope.  Any
        condition that is still genuinely unsafe (dawn, real disconnect) is
        re-detected by the monitor loop within a few seconds.
        """
        with self._lock:
            self._tel              = telescope
            self._park_generation += 1
            self._safety_episode += 1
            self._disconnect_since = None
            self._telescope_attached_at = time.monotonic() if telescope is not None else None
            if telescope is not None:
                self._safe         = True
                self._parked       = False
                self._park_latched = False
                self._park_result = None
                self._reason       = ""
                self._heartbeat_ok = True
                self._twilight      = False
        if telescope is not None:
            logger.info("SafetyManager: telescope attached — safety state reset")

    def start(self) -> None:
        """Install OS signal handlers and start the background monitor thread.

        Must be called from the main thread so signal handlers are valid.
        """
        if not self._enabled:
            logger.info("SafetyManager: disabled — skipping startup")
            return
        self._install_signal_handlers()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._monitor_loop, daemon=True, name="safety-monitor"
        )
        self._thread.start()
        logger.info(
            "SafetyManager started  "
            "(disconnect_timeout=%ds  heartbeat=%ds  dawn=%.1f°  lat=%.4f  lon=%.4f)",
            int(self._disconnect_timeout),
            int(self._heartbeat_interval),
            self._dawn_elevation,
            self._lat,
            self._lon,
        )

    def stop(self) -> None:
        """Signal the monitor thread to exit and wait for it."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
        logger.info("SafetyManager stopped")

    def is_safe(self) -> bool:
        """Return True if it is safe to continue operations."""
        with self._lock:
            return self._safe

    def is_target_safe(self, mag: Optional[float] = None) -> bool:
        """
        Return True if it is safe to observe a target of the given magnitude
        right now.

        Outside twilight (fully dark, or daytime park not in effect) this is
        equivalent to is_safe(). During civil-to-astronomical twilight the
        sky is still too bright for faint targets, so only targets at or
        brighter than ``twilight_bright_mag_limit`` are allowed; an unknown
        magnitude is treated conservatively as not bright enough.
        """
        with self._lock:
            if not self._safe:
                return False
            twilight = self._twilight and not self._dry_run
            limit    = self._twilight_bright_mag_limit
        if not twilight:
            return True
        return mag is not None and mag <= limit

    def reset(self) -> str:
        """Manually clear a latched unsafe/parked state.

        Returns the reason that was cleared (empty string if already safe).
        Any condition that is still genuinely unsafe (dawn, real disconnect)
        is re-detected by the monitor loop within a few seconds, so this is a
        recovery override rather than a way to defeat the watchdog.
        """
        with self._lock:
            prev = self._reason if not self._safe else ""
            self._safe             = True
            self._parked           = False
            self._park_latched     = False
            self._park_result     = None
            self._safety_episode  += 1
            self._reason           = ""
            self._heartbeat_ok     = True
            self._disconnect_since = None
            self._twilight          = False
        logger.warning("SafetyManager: safety state manually reset (was: %s)", prev or "safe")
        return prev

    def min_safe_altitude(self, az_deg: float) -> float:
        """
        Return the minimum safe altitude (degrees) for the given azimuth.

        Linearly interpolates between the 12 horizon-mask knots.  If no mask
        is configured, returns 0.0 (horizon everywhere safe).

        Parameters
        ----------
        az_deg : float
            Azimuth in degrees (0–360, North = 0, clockwise positive).
        """
        mask = self._horizon_mask
        if not mask:
            return 0.0

        # Build a lookup table keyed by azimuth, sorted
        knots: list[tuple[float, float]] = sorted(mask, key=lambda p: p[1] % 360)

        # A degenerate mask (one knot, or all knots at one azimuth) cannot be
        # interpolated — fail safe by applying its highest altitude everywhere.
        if len({round(k[1] % 360, 6) for k in knots}) < 2:
            return max(k[0] for k in knots)

        az = az_deg % 360.0

        # Find the two bracketing knots (wrap-around aware)
        for j in range(len(knots)):
            az0, alt0 = knots[j][1] % 360, knots[j][0]
            az1, alt1 = knots[(j + 1) % len(knots)][1] % 360, knots[(j + 1) % len(knots)][0]

            # Handle wrap from 330° → 0°
            if az1 < az0:
                az1 += 360.0
            if az1 == az0:
                if az == az0 % 360.0:
                    return max(alt0, alt1)
                continue
            if az0 <= az <= az1 or az0 <= az + 360 <= az1:
                t = ((az if az >= az0 else az + 360) - az0) / (az1 - az0)
                return alt0 + t * (alt1 - alt0)

        # Fallback — return the single knot's altitude
        return knots[0][0]

    def is_pointing_safe(self, alt_deg: float, az_deg: float) -> bool:
        """
        Return True if the given Alt/Az coordinate is above the horizon mask.

        An empty mask always returns True.  A coordinate exactly on the mask
        boundary is considered safe.
        """
        return alt_deg >= self.min_safe_altitude(az_deg)

    def status(self) -> dict:
        """Return a snapshot of the current safety state."""
        with self._lock:
            ds = self._disconnect_since
            elapsed = (time.monotonic() - ds) if ds is not None else None

        sun_el: Optional[float] = None
        if self._lat != 0.0 or self._lon != 0.0:
            try:
                sun_el = round(_solar_elevation(self._lat, self._lon, time.time()), 2)
            except Exception:
                pass

        with self._lock:
            return {
                "safe":              self._safe,
                "parked":            self._parked,
                "park_attempted":    self._park_latched,
                "park_state":        self._park_result,
                "reason":            self._reason,
                "heartbeat_ok":      self._heartbeat_ok,
                "last_heartbeat":    self._last_heartbeat,
                "disconnected_secs": round(elapsed, 1) if elapsed is not None else None,
                "sun_elevation":     sun_el,
                "dawn_threshold":    self._dawn_elevation,
                "twilight":          self._twilight,
                "twilight_park_threshold":    self._twilight_park_elevation,
                "twilight_bright_mag_limit":  self._twilight_bright_mag_limit,
                "horizon_mask_knots": len(self._horizon_mask),
                "dry_run":           self._dry_run,
            }

    # ── Signal handling ────────────────────────────────────────────────────────

    def _install_signal_handlers(self) -> None:
        try:
            self._orig_sigint  = signal.signal(signal.SIGINT,  self._handle_sigint)
            self._orig_sigterm = signal.signal(signal.SIGTERM, self._handle_sigterm)
        except (OSError, ValueError):
            logger.warning(
                "SafetyManager: cannot install signal handlers (not main thread)"
            )

    def _signal_interrupts_own_park(self) -> bool:
        """True when this signal arrived on a thread mid-way through its own
        emergency park; the interrupted handler must finish park+disconnect."""
        # No lock: the interrupted frame may hold _lock. The frozenset is
        # replaced atomically, so a plain membership read is safe.
        return threading.get_ident() in self._park_owner_threads

    def _handle_sigint(self, signum, frame) -> None:
        if self._signal_interrupts_own_park():
            logger.warning("SafetyManager: SIGINT during park — finishing the park first")
            self._exit_after_park = True
            return
        logger.warning("SafetyManager: SIGINT received — parking before exit")
        self._emergency_park("SIGINT (Ctrl+C)", wait_if_inflight=True)
        orig = self._orig_sigint
        if callable(orig):
            orig(signum, frame)
        else:
            signal.default_int_handler(signum, frame)

    def _handle_sigterm(self, signum, frame) -> None:
        if self._signal_interrupts_own_park():
            # Returning resumes the interrupted park; its own handler exits.
            logger.warning("SafetyManager: SIGTERM during park — finishing the park first")
            self._exit_after_park = True
            return
        logger.warning("SafetyManager: SIGTERM received — parking before exit")
        self._emergency_park("SIGTERM", wait_if_inflight=True)
        sys.exit(0)

    # ── Monitor loop ───────────────────────────────────────────────────────────

    def _monitor_loop(self) -> None:
        next_check = time.monotonic()

        while not self._stop_event.is_set():
            now = time.monotonic()

            if now >= next_check:
                self._run_connection_check()
                next_check = now + self._heartbeat_interval

            with self._lock:
                safe   = self._safe
                reason = self._reason

            if safe and self._park_at_dawn:
                self._run_dawn_check()
            elif (not safe and self._park_at_dawn
                    and is_twilight_stop_reason(reason)):
                self._run_dawn_clear()

            self._stop_event.wait(timeout=5.0)

    def _run_connection_check(self) -> None:
        with self._lock:
            tel = self._tel
            attached_at = self._telescope_attached_at
        if tel is None:
            return  # Skip heartbeat until telescope is attached

        # Skip disconnect logic for 10s after attachment to allow scope discovery
        if attached_at is not None:
            age = time.monotonic() - attached_at
            if age < 10:
                alive = self._heartbeat()
                with self._lock:
                    self._heartbeat_ok = alive
                    self._last_heartbeat = time.time()
                if alive:
                    self._sync_parked_from_mount()
                return

        alive = self._heartbeat()
        with self._lock:
            self._heartbeat_ok   = alive
            self._last_heartbeat = time.time()

        if alive:
            with self._lock:
                was_lost           = self._disconnect_since is not None
                self._disconnect_since = None
                stale_latch = (
                    not self._safe
                    and self._reason.startswith("telescope unreachable")
                )
                if stale_latch:
                    self._safe = True
                    self._parked = False
                    self._park_latched = False
                    self._park_result = None
                    self._park_generation += 1  # invalidate stale in-flight park commits
                    self._safety_episode += 1
                    self._reason = ""
            self._sync_parked_from_mount()
            if was_lost:
                logger.info("SafetyManager: telescope connection restored")
            if stale_latch:
                logger.warning(
                    "SafetyManager: cleared stale telescope-unreachable latch "
                    "after a successful live heartbeat"
                )
            return

        # Heartbeat failed — attempt reconnect immediately
        logger.warning("SafetyManager: heartbeat failed — attempting reconnect…")
        if self._try_reconnect():
            with self._lock:
                self._disconnect_since = None
                stale_latch = (
                    not self._safe
                    and self._reason.startswith("telescope unreachable")
                )
                if stale_latch:
                    self._safe = True
                    self._parked = False
                    self._park_latched = False
                    self._park_result = None
                    self._park_generation += 1  # invalidate stale in-flight park commits
                    self._safety_episode += 1
                    self._reason = ""
            self._sync_parked_from_mount()
            if stale_latch:
                logger.warning(
                    "SafetyManager: cleared stale telescope-unreachable latch "
                    "after reconnect"
                )
            return

        # All reconnect attempts exhausted
        with self._lock:
            if self._disconnect_since is None:
                self._disconnect_since = time.monotonic()
                logger.error(
                    "SafetyManager: telescope connection lost — "
                    "auto-park in %.0fs if not restored",
                    self._disconnect_timeout,
                )
            elapsed   = time.monotonic() - self._disconnect_since
            remaining = self._disconnect_timeout - elapsed
            safe      = self._safe

        if not safe:
            return

        if remaining <= 0:
            self._emergency_park(
                f"telescope unreachable for {int(elapsed)}s "
                f"(timeout={int(self._disconnect_timeout)}s)"
            )
        else:
            logger.warning(
                "SafetyManager: telescope still unreachable — "
                "auto-park in %.0fs", max(0.0, remaining)
            )

    def _run_dawn_check(self) -> None:
        if self._dry_run:
            return
        if self._lat == 0.0 and self._lon == 0.0:
            return
        try:
            now  = time.time()
            elev = _solar_elevation(self._lat, self._lon, now)
            logger.debug("SafetyManager: sun elevation %.2f°", elev)
            if elev > self._twilight_park_elevation:
                # Name the stop for what the sun is doing: a night that starts
                # mid-twilight parks on a setting sun, not at dawn (#273).
                if _sun_is_setting(self._lat, self._lon, now):
                    label = "twilight (evening)"
                else:
                    label = "dawn"
                self._emergency_park(
                    f"{label} — sun {elev:.1f}° > threshold "
                    f"{self._twilight_park_elevation:.1f}° ({self._twilight_park_type})"
                )
                return
            # Below the hard park boundary — open, but flag civil-to-astronomical
            # twilight so is_target_safe() can restrict to bright targets only.
            with self._lock:
                self._twilight = elev > self._dawn_elevation
        except Exception as exc:
            logger.debug("SafetyManager: dawn check error: %s", exc)

    def _run_dawn_clear(self) -> None:
        """Auto-clear a dawn latch once the sun drops back below the threshold.

        Only fires when unsafe due to a dawn trigger. If the sun is genuinely
        still up, _run_dawn_check will re-latch within seconds of clearing.

        After clearing the latch we also run an immediate connection check so
        the scope is reconnected (if it was disconnected by the emergency park)
        without waiting up to heartbeat_interval seconds — this matters for
        automated overnight multi-dusk sessions.
        """
        if self._dry_run:
            with self._lock:
                if not self._safe and is_twilight_stop_reason(self._reason):
                    self._safe             = True
                    self._parked           = False
                    self._park_latched     = False
                    self._park_result     = None
                    self._reason           = ""
                    self._disconnect_since = None
                    self._twilight          = False
            return
        if self._lat == 0.0 and self._lon == 0.0:
            return
        try:
            elev = _solar_elevation(self._lat, self._lon, time.time())
            if elev <= self._twilight_park_elevation:
                cleared = False
                with self._lock:
                    if not self._safe and is_twilight_stop_reason(self._reason):
                        self._safe             = True
                        self._parked           = False
                        self._park_latched     = False
                        self._park_result     = None
                        self._reason           = ""
                        # Reset so the connection check starts a fresh timeout
                        # rather than continuing a stale counter from daytime.
                        self._disconnect_since = None
                        self._twilight          = elev > self._dawn_elevation
                        cleared = True
                if cleared:
                    logger.info(
                        "SafetyManager: twilight stop latch auto-cleared — sun %.1f° ≤ threshold %.1f° (%s)",
                        elev, self._twilight_park_elevation, self._twilight_park_type,
                    )
                    # Reconnect immediately rather than waiting for the next
                    # scheduled heartbeat poll.
                    self._run_connection_check()
        except Exception as exc:
            logger.debug("SafetyManager: dawn clear check error: %s", exc)

    # ── Heartbeat & reconnect ──────────────────────────────────────────────────

    def record_park_state(self, telescope, parked: bool) -> None:
        """Take the mount's state after a park or unpark commanded elsewhere.

        Without this, ``status()`` keeps the old value until the next
        heartbeat (#342).
        """
        with self._lock:
            # This manager's own park commits its outcome when it finishes.
            if telescope is not self._tel or self._park_in_flight_count > 0:
                return
            self._parked = bool(parked)
            # A read started before the command must not overwrite this.
            self._park_generation += 1

    def _sync_parked_from_mount(self) -> Optional[bool]:
        """Refresh parked state asynchronously without delaying safety checks."""
        with self._lock:
            tel = self._tel
            generation = self._park_generation
            if (tel is None or self._park_refresh_pending is tel
                    or self._park_in_flight_count > 0):
                # A read started during a park could sample a pre-park False
                # and commit after the park confirms; skip it.
                return None
            # Scoped to this attachment: an old telescope's pending read must
            # not block a refresh for its replacement.
            self._park_refresh_pending = tel

        def refresh() -> None:
            try:
                parked = bool(tel.is_parked())
            except Exception as exc:
                logger.debug("SafetyManager: atpark read failed: %s", exc)
            else:
                with self._lock:
                    # Only commit if the same telescope/generation is still
                    # current and no park operation is in flight. A stale
                    # pre-park False read must not overwrite a completed park.
                    if (tel is self._tel
                            and generation == self._park_generation
                            and self._park_in_flight_count == 0):
                        self._parked = parked
            finally:
                with self._lock:
                    if self._park_refresh_pending is tel:
                        self._park_refresh_pending = None

        try:
            threading.Thread(
                target=refresh, daemon=True, name="safety-park-refresh"
            ).start()
        except Exception as exc:
            with self._lock:
                if self._park_refresh_pending is tel:
                    self._park_refresh_pending = None
            logger.debug("SafetyManager: could not start atpark refresh: %s", exc)
        return None

    def _heartbeat(self) -> bool:
        """Ping the telescope with a lightweight GET /connected call.

        Uses the client's dedicated heartbeat session and retries once so a
        single dropped packet — or a momentary collision with in-flight device
        traffic — doesn't register as a connection failure.

        ``ping()`` returns the ALPACA ``connected`` Value. A successful HTTP
        response with ``Value=false`` (e.g. after ``_emergency_park`` called
        ``disconnect()``) must count as failure so we attempt reconnect instead
        of clearing an unreachable latch while the device stays disconnected.
        """
        with self._lock:
            tel = self._tel
        if tel is None:
            return False
        for attempt in (1, 2):
            try:
                if tel._c.ping(timeout=self._heartbeat_timeout):
                    return True
                logger.debug(
                    "SafetyManager: heartbeat attempt %d: device reports "
                    "connected=false",
                    attempt,
                )
            except Exception as exc:
                logger.debug(
                    "SafetyManager: heartbeat attempt %d failed: %s", attempt, exc
                )
            if attempt < 2:
                self._stop_event.wait(timeout=0.5)
        return False

    def _try_reconnect(self) -> bool:
        """
        Attempt to re-establish the ALPACA connection.
        Returns True if any attempt succeeds.
        """
        with self._lock:
            tel = self._tel
        if tel is None:
            return False

        for attempt in range(1, self._reconnect_attempts + 1):
            logger.info(
                "SafetyManager: reconnect attempt %d/%d…",
                attempt, self._reconnect_attempts,
            )
            try:
                tel.connect()
                logger.info(
                    "SafetyManager: reconnected on attempt %d", attempt
                )
                return True
            except Exception as exc:
                logger.warning(
                    "SafetyManager: reconnect attempt %d failed: %s", attempt, exc
                )
                if attempt < self._reconnect_attempts:
                    self._stop_event.wait(timeout=self._reconnect_delay)

        logger.error("SafetyManager: all %d reconnect attempts failed", self._reconnect_attempts)
        return False

    # ── Emergency park ─────────────────────────────────────────────────────────

    def emergency_park(self, reason: str) -> None:
        """Public entry for external triggers (e.g. prolonged cloud disconnect)."""
        self._emergency_park(reason)

    @staticmethod
    def _is_auto_clearing_reason(reason: str) -> bool:
        """Stops the manager clears on its own when the condition passes."""
        return bool(reason) and (is_twilight_stop_reason(reason)
                                 or reason.startswith("telescope unreachable"))

    def _wait_for_other_parks(self) -> None:
        deadline = time.monotonic() + _PARK_WAIT_S
        with self._park_condition:
            while self._park_in_flight_count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._park_condition.wait(timeout=remaining)

    def _emergency_park(self, reason: str, *, wait_if_inflight: bool = False) -> None:
        """Mark the system unsafe and park once for the current safety episode.

        Duplicate triggers still record a stronger non-solar stop reason. Signal
        handlers wait for every in-flight park to finish before shutdown.
        """
        if (wait_if_inflight
                and threading.get_ident() not in self._park_owner_threads):
            # A shutdown signal waits for every park still outstanding, even
            # when reset() cleared the latch, before it starts its own park.
            self._wait_for_other_parks()

        with self._lock:
            already_latched = self._park_latched
            if already_latched:
                # One stop per safety episode: keep the episode's reason, as
                # the base did once parked. Replacing a completed twilight
                # stop with a later reason (e.g. a cloud timeout) would leave
                # a non-solar stop that darkness can never clear, and the
                # dashboard's error would not follow the change.
                self._safe = False
                upgraded = False
                if not self._reason:
                    self._reason = reason
                elif (self._is_auto_clearing_reason(self._reason)
                      and not self._is_auto_clearing_reason(reason)
                      ):
                    # A stop that clears by itself (twilight, or a mount that
                    # comes back) must not swallow an independent stop such
                    # as a cloud timeout: the dashboard does not retry that
                    # during the same outage.
                    self._reason = reason
                    upgraded = True
                    upgraded_generation = self._safety_episode
                    upgraded_reason = reason
                in_flight = self._park_in_flight_count > 0
                owns_park = threading.get_ident() in self._park_owner_threads
                tel = self._tel
                generation = None
            else:
                self._park_latched = True
                self._park_generation += 1
                generation = self._park_generation
                # Keep the last mount observation; the park outcome or the
                # next atpark read updates it.
                self._safe = False
                self._reason = reason
                tel = self._tel
                self._park_in_flight_count += 1
                self._park_owner_threads = self._park_owner_threads | {threading.get_ident()}
                in_flight = True

        if already_latched and upgraded and self._on_unsafe:
            # Let the dashboard publish the stronger reason; no second park.
            # Run it off this thread: a signal handler must never block on a
            # lock the interrupted main thread may hold.
            def _notify(cb=self._on_unsafe, episode=upgraded_generation,
                        expected=upgraded_reason) -> None:
                with self._lock:
                    # The episode was reset or replaced before this ran: a
                    # late notice must not cancel a successor schedule.
                    if (self._safe or not self._park_latched
                            or self._safety_episode != episode
                            or self._reason != expected):
                        logger.info("SafetyManager: skipping stale stop-reason update")
                        return
                try:
                    cb()
                except Exception as exc:
                    logger.warning("SafetyManager: on_unsafe callback raised: %s", exc)
            try:
                threading.Thread(target=_notify, daemon=True,
                                 name="safety-reason-update").start()
            except Exception as exc:
                logger.warning("SafetyManager: could not publish new stop reason: %s", exc)

        if already_latched:
            # A nested signal on the thread that already owns the park (it
            # interrupted that park's frame) must not wait for work only the
            # interrupted frame can finish; defer to it.
            if wait_if_inflight and in_flight and not owns_park:
                deadline = time.monotonic() + _PARK_WAIT_S
                with self._park_condition:
                    while self._park_in_flight_count:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._park_condition.wait(timeout=remaining)
            return

        logger.critical("SafetyManager: EMERGENCY PARK — %s", reason)
        if self._on_unsafe:
            try:
                self._on_unsafe()
            except Exception as exc:
                logger.warning("SafetyManager: on_unsafe callback raised: %s", exc)

        parked = False
        park_known = False  # True once the park command gave a definite answer
        try:
            if tel is None:
                logger.error("SafetyManager: no telescope attached; park was not issued")
            else:
                try:
                    logger.info("SafetyManager: sending park command to telescope…")
                    result = tel.park()
                    park_known = True
                    if result == PARK_TRACKING_STOPPED:
                        logger.warning(
                            "SafetyManager: Park unsupported by this driver — "
                            "tracking stopped instead (mount not parked)"
                        )
                    else:
                        parked = True
                        logger.info("SafetyManager: telescope parked successfully")
                except Exception as exc:
                    # The mount may still have parked; leave parked state to
                    # the next atpark read instead of asserting False.
                    logger.error("SafetyManager: park command failed: %s", exc)
                # Publish a confirmed outcome before the disconnect request.
                with self._lock:
                    if (park_known and tel is self._tel
                            and generation == self._park_generation):
                        self._parked = parked
                try:
                    tel.disconnect()
                except Exception:
                    pass
        finally:
            with self._park_condition:
                if tel is self._tel and generation == self._park_generation:
                    if park_known:
                        self._parked = parked
                    if not park_known:
                        self._park_result = "failed"
                    elif parked:
                        self._park_result = "parked"
                    else:
                        self._park_result = PARK_TRACKING_STOPPED
                    # Invalidate any refresh that began before completion; a
                    # refresh started after this point captures the new value.
                    self._park_generation += 1
                self._park_in_flight_count = max(0, self._park_in_flight_count - 1)
                self._park_owner_threads = self._park_owner_threads - {threading.get_ident()}
                self._park_condition.notify_all()
        if (self._exit_after_park
                and threading.current_thread() is threading.main_thread()):
            # A shutdown signal arrived during this park and deferred to it.
            self._exit_after_park = False
            logger.warning("SafetyManager: park finished — exiting for deferred signal")
            sys.exit(0)
