"""
SafetyManager — protective watchdog for the Seestar telescope.

Responsibilities
----------------
* Periodic heartbeat to verify the telescope is still reachable.
* Retry / reconnect logic for transient connection dropouts.
* Auto-park when the telescope is unreachable beyond a configurable timeout.
* Auto-park at astronomical (or nautical / civil) dawn.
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

logger = logging.getLogger(__name__)

_DAWN_ELEVATIONS = {
    "astronomical": -18.0,
    "nautical":     -12.0,
    "civil":         -6.0,
}

# Prefixes of the reasons that mean "the sun parked us": a morning dawn stop
# or an evening twilight stop.  Both are routine and both auto-clear once the
# sun drops below the park threshold, so latch checks must accept either
# (issue #273).
_SUN_STOP_REASON_PREFIXES = ("dawn", "twilight")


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


def sun_is_rising(lat_deg: float, lon_deg: float,
                  utc_unix: Optional[float] = None,
                  span_s: float = 600.0) -> bool:
    """True if the sun's elevation climbs over the next ``span_s`` seconds.

    Tells evening twilight from a morning dawn stop, so the safety reason
    names the one that is actually happening (issue #273).
    """
    t = time.time() if utc_unix is None else utc_unix
    return (_solar_elevation(lat_deg, lon_deg, t + span_s)
            > _solar_elevation(lat_deg, lon_deg, t))


def is_sun_stop_reason(reason: object) -> bool:
    """True for a dawn or evening-twilight stop — the self-clearing latches."""
    return str(reason).startswith(_SUN_STOP_REASON_PREFIXES)


# ── SafetyManager ─────────────────────────────────────────────────────────────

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
        self._park_generation = 0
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
        # _parked is what the mount reports after a park; _park_attempted is
        # the latch that stops us retrying a park we already sent.  They differ
        # when a driver has no Park (Seestar: tracking stopped instead), and
        # the safety status must not claim a park the mount never did (#273).
        self._parked           : bool            = False
        self._park_attempted   : bool            = False
        self._park_result      : Optional[str]   = None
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
            self._disconnect_since = None
            self._telescope_attached_at = time.monotonic() if telescope is not None else None
            if telescope is not None:
                self._safe         = True
                self._parked       = False
                self._park_attempted = False
                self._park_result  = None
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
            self._park_attempted   = False
            self._park_result      = None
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
                "park_attempted":    self._park_attempted,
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

    def _handle_sigint(self, signum, frame) -> None:
        logger.warning("SafetyManager: SIGINT received — parking before exit")
        self._emergency_park("SIGINT (Ctrl+C)", wait_if_inflight=True)
        orig = self._orig_sigint
        if callable(orig):
            orig(signum, frame)
        else:
            signal.default_int_handler(signum, frame)

    def _handle_sigterm(self, signum, frame) -> None:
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
            elif not safe and self._park_at_dawn and is_sun_stop_reason(reason):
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
                    self._park_attempted = False
                    self._park_result = None
                    self._reason = ""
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
                    self._park_attempted = False
                    self._park_result = None
                    self._reason = ""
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
            elev = _solar_elevation(self._lat, self._lon, time.time())
            logger.debug("SafetyManager: sun elevation %.2f°", elev)
            if elev > self._twilight_park_elevation:
                # Name the stop after what the sun is doing: it parks at dusk
                # in the evening and at dawn in the morning (issue #273).
                label = ("dawn" if sun_is_rising(self._lat, self._lon)
                         else "twilight (evening)")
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
                if not self._safe and is_sun_stop_reason(self._reason):
                    self._safe             = True
                    self._parked           = False
                    self._park_attempted   = False
                    self._park_result      = None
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
                    if not self._safe and is_sun_stop_reason(self._reason):
                        self._safe             = True
                        self._parked           = False
                        self._park_attempted   = False
                        self._park_result      = None
                        self._reason           = ""
                        # Reset so the connection check starts a fresh timeout
                        # rather than continuing a stale counter from daytime.
                        self._disconnect_since = None
                        self._twilight          = elev > self._dawn_elevation
                        cleared = True
                if cleared:
                    logger.info(
                        "SafetyManager: dawn latch auto-cleared — sun %.1f° ≤ threshold %.1f° (%s)",
                        elev, self._twilight_park_elevation, self._twilight_park_type,
                    )
                    # Reconnect immediately rather than waiting for the next
                    # scheduled heartbeat poll.
                    self._run_connection_check()
        except Exception as exc:
            logger.debug("SafetyManager: dawn clear check error: %s", exc)

    # ── Heartbeat & reconnect ──────────────────────────────────────────────────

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

    def _emergency_park(self, reason: str, *, wait_if_inflight: bool = False) -> None:
        """Stop once per safety episode, preserving overlapping stop reasons."""
        with self._lock:
            already_attempted = self._park_attempted
            if already_attempted:
                self._safe = False
                if (not self._reason or
                        (is_sun_stop_reason(self._reason)
                         and not is_sun_stop_reason(reason))):
                    self._reason = reason
                in_flight = self._park_in_flight_count > 0
                tel = self._tel
                generation = None
            else:
                self._safe = False
                self._reason = reason
                self._park_attempted = True
                self._parked = False
                self._park_generation += 1
                generation = self._park_generation
                self._park_in_flight_count += 1
                in_flight = True
                tel = self._tel

        if already_attempted:
            if wait_if_inflight and in_flight:
                deadline = time.monotonic() + 180.0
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

        park_result = "failed"
        try:
            if tel is None:
                logger.error("SafetyManager: no telescope attached; park was not issued")
            else:
                try:
                    logger.info("SafetyManager: sending park command to telescope…")
                    result = tel.park()
                    if result == "tracking_stopped":
                        park_result = "tracking_stopped"
                        logger.warning(
                            "SafetyManager: Park unsupported by this driver — "
                            "tracking stopped instead"
                        )
                    else:
                        park_result = "parked"
                        logger.info("SafetyManager: telescope parked successfully")
                except Exception as exc:
                    logger.error("SafetyManager: park command failed: %s", exc)
                try:
                    tel.disconnect()
                except Exception:
                    pass
        finally:
            with self._park_condition:
                if tel is self._tel and generation == self._park_generation:
                    self._parked = park_result == "parked"
                    self._park_result = park_result
                    self._park_generation += 1
                self._park_in_flight_count = max(0, self._park_in_flight_count - 1)
                self._park_condition.notify_all()
