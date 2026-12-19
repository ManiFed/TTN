"""
ALPACA Telescope device wrapper.

Covers the subset of the ITelescopeV3 interface needed for basic slew,
park, and tracking operations.
"""

import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from .client import AlpacaClient, AlpacaError, NOT_IMPLEMENTED

logger = logging.getLogger(__name__)

# Seestar firmware sometimes answers GET rightascension/declination with
# ErrorNumber 1279 "The given key 'RA' was not present in the dictionary"
# (its position cache is mid-refresh). That is a transient read, not a lost
# connection (Starfront 2026-09-26, related #133): retry after a short backoff.
_POSITION_RETRY_DELAYS_S = (0.25, 0.75)
_UTCDate_VERIFY_DELAY_S = 0.5


# Results of Telescope.park() (issue #203).
PARK_PARKED = "parked"
PARK_TRACKING_STOPPED = "tracking_stopped"
_TRACKING_STOP_VERIFY_TIMEOUT_S = 5.0
_TRACKING_STOP_READ_TIMEOUT_S = 2.0


class SlewCancelled(Exception):
    """A slew was stopped by its cancel_check; the mount was told to abort."""


def is_equipment_moving_error(exc: BaseException) -> bool:
    """True when the driver refused a command because the mount is still moving.

    The Seestar answers a goto sent mid-slew with ErrorNumber 1279 and a
    message naming ``equipment_is_moving`` (issue #264). That is a "try again
    when it stops" answer, not a failure of the goto itself.
    """
    if not isinstance(exc, AlpacaError):
        return False
    text = str(exc).lower()
    return "equipment_is_moving" in text or "equipment is moving" in text


def is_transient_position_error(exc: BaseException) -> bool:
    """True for the Seestar 1279 missing-key position read (see above)."""
    if not isinstance(exc, AlpacaError):
        return False
    return (getattr(exc, "code", 0) == 1279
            and "not present in the dictionary" in str(exc).lower())


# ASCOM error numbers a driver uses when a site property is read-only or the
# value is refused. SiteElevation in particular is not settable on every
# Seestar firmware; that must never fail the sync (issue #149).
_NOT_SETTABLE_CODES = (NOT_IMPLEMENTED, 0x401, 0x402, 0x40B)


def format_utc_iso(dt: Optional[datetime] = None) -> str:
    """ISO 8601 UTC with millisecond precision and a ``Z`` suffix.

    This is the form the ALPACA spec gives for ``UTCDate``
    (e.g. ``2026-11-13T03:04:05.678Z``).
    """
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_utc_iso(value: Any) -> Optional[datetime]:
    """Parse a device ``UTCDate`` string into an aware UTC datetime.

    Tolerates a ``Z`` or explicit offset, no zone at all (treated as UTC),
    and 0-7 fractional-second digits (.NET drivers emit 7). None if unparsable.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Normalise the fractional part to 6 digits for fromisoformat on 3.10.
    if "." in text:
        head, _, rest = text.partition(".")
        digits = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            digits += rest[i]
            i += 1
        text = head + "." + (digits[:6].ljust(6, "0")) + rest[i:]
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clock_offset_seconds(device_utc: Any, node_now: Optional[datetime] = None) -> Optional[float]:
    """Device clock minus node clock, in seconds (positive = device ahead).

    None when the device value cannot be parsed.
    """
    dev = parse_utc_iso(device_utc)
    if dev is None:
        return None
    if node_now is None:
        node_now = datetime.now(timezone.utc)
    elif node_now.tzinfo is None:
        node_now = node_now.replace(tzinfo=timezone.utc)
    return round((dev - node_now).total_seconds(), 3)


#: Mount clock error, in seconds, still counted as correct after a sync.
#: Two ALPACA round trips sit between the node's clock and the device's.
CLOCK_TOLERANCE_S = 2.0


def _clock_is_off(offset: Any) -> bool:
    return isinstance(offset, (int, float)) and abs(offset) > CLOCK_TOLERANCE_S


# Seestar arm position by reported altitude, in degrees.
ARM_CLOSED_MAX_ALT_DEG = -80.0
ARM_OPEN_MIN_ALT_DEG = -10.0



class Telescope:
    def __init__(self, host: str, port: int, device_number: int = 0, api_version: int = 1):
        self._c = AlpacaClient(host, port, "telescope", device_number, api_version)

    # --- lifecycle -----------------------------------------------------------

    def connect(self) -> None:
        self._c.connect()
        name = self._c.name()
        logger.info("Telescope connected: %s", name)

    def disconnect(self) -> None:
        self._c.disconnect()
        logger.info("Telescope disconnected")

    # --- state queries -------------------------------------------------------

    def is_slewing(self) -> bool:
        return bool(self._c._get("slewing"))

    def slewing_state(self) -> "bool | None":
        """Slewing as the driver reported it: True, False, or None when the
        value is not a boolean (e.g. null). ``is_slewing`` turns null into
        False, which must not count as "the mount stopped" (#275)."""
        raw = self._c._get("slewing")
        return raw if isinstance(raw, bool) else None

    def set_native_mount(self, native) -> None:
        """Attach native Seestar control on a verified LAN device.

        Used for unsupported ALPACA park/unpark and clock recovery.
        """
        self._native = native
        self._native_parked = False

    def _forget_native_park(self) -> None:
        self._native_parked = False

    def is_parked(self) -> bool:
        # A native park closed the arm, but an ALPACA driver without Park
        # never reports AtPark; remember it until the mount is moved (#203).
        if getattr(self, "_native_parked", False):
            return True
        return bool(self._c._get("atpark"))

    def altitude(self) -> float:
        return float(self._c._get("altitude"))

    def arm_position(self) -> Optional[int]:
        """Where a Seestar's arm is: 1 closed, 3 open, None if unclear.

        A folded Seestar reports pointing straight down (about -90 degrees).
        ``atpark`` stays false for an arm that is closed, so it cannot be used.
        """
        altitude = self.altitude()
        if altitude <= ARM_CLOSED_MAX_ALT_DEG:
            return 1
        if altitude >= ARM_OPEN_MIN_ALT_DEG:
            return 3
        return None

    def begin_arm_open_goto(self, latitude: float) -> None:
        """Open a closed Seestar arm with a goto, which ``unpark`` does not do.

        The target is on the meridian, 60 degrees up, toward the equator.
        Alt-az slews are not implemented by the driver, so it is given as
        RA/Dec. Tracking cannot be enabled first: the mount refuses it while
        the arm points below the horizon.
        """
        ra = float(self._c._get("siderealtime")) % 24.0
        dec = latitude - 30.0 if latitude >= 0 else latitude + 30.0
        self.begin_slew(ra, dec)

    def is_tracking(self) -> bool:
        return bool(self._c._get("tracking"))

    def _get_position(self, attribute: str) -> float:
        for delay in _POSITION_RETRY_DELAYS_S:
            try:
                return float(self._c._get(attribute))
            except AlpacaError as exc:
                if not is_transient_position_error(exc):
                    raise
                logger.info("%s read hit transient Seestar 1279 (%s) — retrying in %.2fs",
                            attribute, exc, delay)
                time.sleep(delay)
        return float(self._c._get(attribute))

    def read_site_and_time(self) -> dict:
        """Read-only: the mount's own idea of where and when it is.

        Returns ``utcdate``, ``sitelatitude``, ``sitelongitude`` and
        ``siteelevation`` straight from the device (None for any that fail
        to read, with the reason under ``errors``), plus ``clock_offset_s``
        = device UTC minus this node's UTC. A Seestar that lost its clock on
        a power cycle tracks at the wrong rate while still reporting
        ``tracking: true`` (issue #149) -- this is how to see that.
        """
        out = self._read_mount_clock()
        for attr in ("sitelatitude", "sitelongitude", "siteelevation"):
            try:
                out[attr] = float(self._c._get(attr))
            except Exception as exc:  # noqa: BLE001 - read is diagnostic only
                out[attr] = None
                out["errors"][attr] = str(exc)
        return out

    def _read_mount_clock(self) -> dict:
        out: dict = {"utcdate": None, "errors": {}}
        # Sample the node clock around the utcdate GET itself (request/response
        # midpoint), so slow or timed-out site reads never inflate the offset.
        before = datetime.now(timezone.utc)
        try:
            out["utcdate"] = self._c._get("utcdate")
        except Exception as exc:  # noqa: BLE001 - read is diagnostic only
            out["errors"]["utcdate"] = str(exc)
        after = datetime.now(timezone.utc)
        node_now = before + (after - before) / 2
        out["node_utc"] = format_utc_iso(node_now)
        out["clock_offset_s"] = clock_offset_seconds(out["utcdate"], node_now)
        return out

    def _settled_mount_clock(self) -> dict:
        """The mount clock, read a second time if the first read looks wrong."""
        clock = self._read_mount_clock()
        if _clock_is_off(clock["clock_offset_s"]):
            # Some Seestar firmware applies UTCDate asynchronously. A stale
            # immediate read can expose its local-time cache (issue #345).
            time.sleep(_UTCDate_VERIFY_DELAY_S)
            clock = self._read_mount_clock()
        return clock

    def sync_site_and_time(self, lat: float, lon: float,
                           elev_m: Optional[float] = None,
                           now: Optional[datetime] = None, *,
                           manual: bool = False) -> dict:
        """Push site latitude/longitude/elevation and UTC time to the mount.

        ``lon`` is east-positive (ASCOM convention; Texas is negative).
        The time is only written if the mount's clock is off or unreadable.
        Every PUT is fail-soft: a refusal is logged and recorded under
        ``errors`` but never raised, so a driver that does not implement a
        setter cannot block connect/slew/tracking. ``siteelevation`` refusals
        with a not-settable/not-implemented code are expected and logged at
        INFO. The values are read back afterwards and returned
        (see :meth:`read_site_and_time`), along with ``sent`` and ``ok``.
        If ALPACA leaves a measurable clock offset, the native Seestar clock
        setter is tried when native control is attached; ALPACA UTCDate
        verifies the result. This runs on automatic and manual syncs, so an
        ignored UTCDate update cannot leave the clock wrong all night.
        For a manual sync, ``ok`` requires a verified clock as well as successful
        site writes.
        """
        sent: dict = {}
        errors: dict = {}

        def _put(action: str, key: str, value: Any, optional: bool = False) -> None:
            sent[action] = value
            try:
                self._c._put(action, **{key: value})
            except AlpacaError as exc:
                errors[action] = str(exc)
                if optional and getattr(exc, "code", 0) in _NOT_SETTABLE_CODES:
                    logger.info("Mount %s not settable (%s) - skipped", action, exc)
                else:
                    logger.warning("Mount %s sync failed: %s", action, exc)
            except Exception as exc:  # noqa: BLE001 - transport errors fail soft too
                errors[action] = str(exc)
                logger.warning("Mount %s sync failed: %s", action, exc)

        _put("sitelatitude", "SiteLatitude", float(lat))
        _put("sitelongitude", "SiteLongitude", float(lon))
        if elev_m is not None:
            _put("siteelevation", "SiteElevation", float(elev_m), optional=True)
        # Time last, so it is as fresh as possible when the mount applies it.
        # Issue #338: the Seestar's UTCDate setter can knock a good clock ~12 h
        # off, so only write the time if the clock is wrong or unreadable.
        before = self._settled_mount_clock()["clock_offset_s"]
        if before is None or _clock_is_off(before):
            _put("utcdate", "UTCDate", format_utc_iso(now))

        def _read_back() -> dict:
            readback = self.read_site_and_time()
            if "utcdate" not in errors and _clock_is_off(readback["clock_offset_s"]):
                time.sleep(_UTCDate_VERIFY_DELAY_S)  # issue #345, as above
                readback = self.read_site_and_time()
            return readback

        readback = _read_back()
        offset = readback.get("clock_offset_s")
        if "utcdate" not in errors and _clock_is_off(offset):
            # Issue #261: the mount took the time without error and its clock
            # did not move. Try once more with a fresh time before saying so.
            # If no time was sent yet, the clock went wrong during this sync.
            if "utcdate" in sent:
                logger.warning("Mount clock still %+.3f s off after UTCDate "
                               "sync; retrying once", offset)
            else:
                logger.warning("Mount clock %+.3f s off after site sync; "
                               "writing UTCDate", offset)
            _put("utcdate", "UTCDate", format_utc_iso())
            readback = _read_back()
            offset = readback.get("clock_offset_s")
        native = getattr(self, "_native", None)
        # Issue #261: a Seestar can accept UTCDate without moving its clock.
        # Recover through native control on every sync, not only manual ones,
        # or the automatic connect/slew sync leaves the mount wrong all night.
        if (native is not None
                and isinstance(offset, (int, float))
                and abs(offset) > CLOCK_TOLERANCE_S):
            try:
                native.set_utc_time()
            except Exception as exc:  # noqa: BLE001 - native control is fail-soft
                logger.warning("Native Seestar clock sync failed: %s", exc)
                readback["warning"] = (
                    "The Seestar's clock is still off and the native time update "
                    "failed. Check the node log or set the time from the Seestar app.")
            else:
                clock = self._settled_mount_clock()
                readback["errors"].pop("utcdate", None)
                readback["errors"].update(clock.pop("errors"))
                readback.update(clock)
                offset = clock["clock_offset_s"]
                if offset is None:
                    readback["warning"] = (
                        "The Seestar accepted the native time update, but its "
                        "clock could not be verified through ALPACA.")
                elif abs(offset) > CLOCK_TOLERANCE_S:
                    readback["warning"] = (
                        f"The Seestar accepted the native time update, but its "
                        f"clock is still {offset:+.1f} s off. Set the time from "
                        "the Seestar app and read it back again.")
                else:
                    readback["clock_sync_method"] = "seestar_native"
        readback["sent"] = sent
        readback["put_errors"] = errors
        critical = [a for a in ("sitelatitude", "sitelongitude", "utcdate") if a in errors]
        if readback.get("clock_sync_method") == "seestar_native":
            critical = [attr for attr in critical if attr != "utcdate"]
        if isinstance(offset, (int, float)):
            readback["clock_corrected"] = abs(offset) <= CLOCK_TOLERANCE_S
            if (not readback["clock_corrected"] and "utcdate" not in errors
                    and "warning" not in readback):
                readback["warning"] = (
                    f"The mount accepted the time but its clock is still "
                    f"{offset:+.1f} s off, so it appears to have ignored the update. "
                    "Setting the time from the "
                    "Seestar app, or power-cycling the mount and syncing "
                    "again, may be needed.")
        readback["ok"] = not critical and (
            not manual or readback.get("clock_corrected") is True)
        if manual and offset is None:
            readback.setdefault("warning", "The mount's clock could not be verified.")
        logger.info(
            "Mount site/time sync: lat=%.4f lon=%.4f elev=%s utc=%s -> device utc=%s "
            "offset=%ss%s",
            float(lat), float(lon), elev_m, sent.get("utcdate"),
            readback.get("utcdate"), readback.get("clock_offset_s"),
            f" (failed: {', '.join(sorted(errors))})" if errors else "",
        )
        return readback

    def ra(self) -> float:
        return self._get_position("rightascension")

    def dec(self) -> float:
        return self._get_position("declination")

    # --- commands ------------------------------------------------------------

    def set_tracking(self, enabled: bool) -> None:
        if enabled:
            self._forget_native_park()
        self._c._put("tracking", Tracking=enabled)
        logger.info("Tracking set to %s", enabled)

    def sync_to_coordinates(self, ra: float, dec: float) -> None:
        """Tell the mount it is currently pointed at *ra* (hours), *dec* (deg)."""
        self._c._put("synctocoordinates", timeout=30, RightAscension=ra, Declination=dec)
        logger.info("Mount synced: RA=%.4f h  Dec=%.4f °", ra, dec)

    def begin_slew(self, ra: float, dec: float) -> None:
        """Issue the async slew command and return immediately without polling."""
        self._forget_native_park()
        self._c._put("slewtocoordinatesasync", timeout=30, RightAscension=ra, Declination=dec)
        logger.info("Slew commanded: RA=%.4f h  Dec=%.4f °", ra, dec)

    def begin_slew_altaz(self, alt: float, az: float) -> None:
        """Slew to alt-az coordinates asynchronously (alt-az mounts or fixed-point goto)."""
        self._forget_native_park()
        self._c._put("slewtoaltazasync", timeout=30, Altitude=alt, Azimuth=az)
        logger.info("Alt-Az slew commanded: Alt=%.4f °  Az=%.4f °", alt, az)

    def abort_slew(self) -> None:
        """Stop any mount motion now (ALPACA AbortSlew)."""
        self._c._put("abortslew", timeout=10)
        logger.warning("Slew aborted")

    def slew_to_coordinates(self, ra: float, dec: float,
                            cancel_check: Optional[Any] = None) -> bool:
        """
        Slew to equatorial coordinates and wait until the mount stops moving.

        ra  – Right ascension in decimal hours (0–24)
        dec – Declination in decimal degrees (-90 to +90)
        cancel_check – optional zero-arg callable polled while the mount
                       moves. When it returns True the slew is aborted
                       (AbortSlew) and SlewCancelled is raised, so a cancelled
                       caller does not ride the goto to its end (issue #275).

        Returns True when the slew was seen to start (or the mount moved),
        False when the mount never reported Slewing=True and its position did
        not change — the command was not acted on (issue #265).
        """
        start_time = time.monotonic()
        start_ra, start_dec = self.ra(), self.dec()
        try:
            tracking = self.is_tracking()
        except Exception:
            tracking = False
        logger.info("Current position  RA=%.4f h  Dec=%.4f °", start_ra, start_dec)
        logger.info("Slewing to        RA=%.4f h  Dec=%.4f °", ra, dec)

        self._forget_native_park()
        self._c._put("slewtocoordinatesasync", timeout=120, RightAscension=ra, Declination=dec)

        # Some drivers return from the async PUT before the mount has begun
        # moving, so is_slewing() may read False for a brief window right after
        # the command is accepted. Wait up to 5 s for slewing to go True first.
        slew_started = self._c.wait_for_either(
            lambda: self.is_slewing(), timeout=5, label="slew start"
        )
        if not slew_started:
            end_ra, end_dec = self.ra(), self.dec()
            elapsed = max(0.0, time.monotonic() - start_time)

            def separation_deg(ra1_hours, dec1_deg, ra2_hours, dec2_deg):
                dra = math.radians(((ra1_hours - ra2_hours + 12.0) % 24.0 - 12.0) * 15.0)
                d1, d2 = math.radians(dec1_deg), math.radians(dec2_deg)
                hav = (math.sin((d1 - d2) / 2.0) ** 2
                       + math.cos(d1) * math.cos(d2) * math.sin(dra / 2.0) ** 2)
                return math.degrees(2.0 * math.asin(min(1.0, math.sqrt(hav))))

            # An already-reached destination (or a completed fast slew) is
            # success even when the driver never raises Slewing=True.
            target_error_deg = separation_deg(end_ra, end_dec, ra, dec)
            at_target = target_error_deg <= 0.03  # 1.8 arcmin

            motion_deg = separation_deg(start_ra, start_dec, end_ra, end_dec)
            # With tracking off, a stationary mount can show up to one
            # sidereal-rate of apparent sky drift in reported coordinates.
            drift_deg = 15.041 / 3600.0 * elapsed if not tracking else 0.0
            moved = motion_deg > drift_deg + 0.01  # plus 36 arcsec tolerance
            succeeded = at_target or moved
            logger.warning(
                "Mount never reported Slewing=True — %s. "
                "Commanded RA=%.4f h Dec=%.4f °; position after command: "
                "RA=%.4f h  Dec=%.4f °",
                "it reached the target" if at_target else
                "it moved beyond expected sky drift" if moved else "it did not move",
                ra, dec, end_ra, end_dec,
            )
            return succeeded

        if cancel_check is None:
            self._c.wait_for(lambda: not self.is_slewing(), timeout=120,
                             label="slew complete")
        else:
            self._wait_slew_or_cancel(cancel_check, timeout=120)
        end_ra, end_dec = self.ra(), self.dec()
        logger.info(
            "Slew complete — RA=%.4f h  Dec=%.4f °  (ΔRA=%.4f h  ΔDec=%.4f °)",
            end_ra, end_dec, end_ra - start_ra, end_dec - start_dec,
        )
        return True

    def _wait_slew_or_cancel(self, cancel_check, timeout: float,
                             poll_interval: float = 0.5) -> None:
        """Wait for the slew to end; abort it as soon as cancel_check is True."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cancelled = False
            try:
                cancelled = bool(cancel_check())
            except Exception as exc:  # noqa: BLE001 - a bad check never hangs a slew
                logger.debug("Slew cancel check failed: %s", exc)
            if cancelled:
                try:
                    self.abort_slew()
                except Exception as exc:  # noqa: BLE001 - report, still stop waiting
                    logger.error("AbortSlew failed after cancel: %s", exc)
                    raise SlewCancelled(
                        f"Slew cancelled, but AbortSlew failed: {exc}") from exc
                raise SlewCancelled("Slew cancelled; mount told to stop")
            if not self.is_slewing():
                return
            time.sleep(poll_interval)
        raise TimeoutError("Timed out waiting for: slew complete")

    def verify_movement(self, ra_delta: float = 0.1, dec_delta: float = 0.0) -> bool:
        """
        Slew by a small delta, confirm the mount actually moved, then return to
        the start position.  Intended for daytime / remote sanity checks.
        Returns True if movement was confirmed.
        """
        start_ra, start_dec = self.ra(), self.dec()
        print("\n=== Movement Verification ===")
        print(f"Start position:   RA={start_ra:.4f} h   Dec={start_dec:.4f} °")
        print(f"Commanding slew:  ΔRA={ra_delta:+.4f} h  ΔDec={dec_delta:+.4f} °")

        self.slew_to_coordinates(start_ra + ra_delta, start_dec + dec_delta)

        end_ra, end_dec = self.ra(), self.dec()
        actual_ra_delta = abs(end_ra - start_ra)
        actual_dec_delta = abs(end_dec - start_dec)
        moved = actual_ra_delta > 0.0001 or actual_dec_delta > 0.0001

        if moved:
            print(
                f"Result:           PASSED — "
                f"ΔRA={actual_ra_delta:.4f} h  ΔDec={actual_dec_delta:.4f} °"
            )
        else:
            print(
                f"Result:           FAILED — position unchanged after slew "
                f"(ΔRA={actual_ra_delta:.6f} h  ΔDec={actual_dec_delta:.6f} °)"
            )

        print("Returning to start position…")
        self.slew_to_coordinates(start_ra, start_dec)
        print("=== Verification complete ===\n")
        return moved

    def move_axis(self, axis: int, rate: float) -> None:
        """Move the specified axis at rate (deg/s). rate=0 stops movement."""
        if rate:
            self._forget_native_park()
        self._c._put("moveaxis", Axis=axis, Rate=rate)
        logger.debug("MoveAxis axis=%d rate=%.4f deg/s", axis, rate)

    def _confirm_tracking_stopped(
        self, timeout: float = _TRACKING_STOP_VERIFY_TIMEOUT_S
    ) -> None:
        """Poll until the mount reports an explicit Boolean tracking=false.

        Polling is bounded by *timeout*: each GET is given only the time
        left in the budget (capped at _TRACKING_STOP_READ_TIMEOUT_S), no new
        read starts after the deadline, and a reading that arrives after the
        deadline is not accepted. That keeps an unresponsive driver from
        holding the dashboard's device lock or delaying a safety disconnect
        for the HTTP client's default ten seconds per read. Requests applies
        that timeout per socket read, so a driver that trickles its response
        a byte at a time can still stretch the one in-flight read past the
        budget; such a reading is then rejected as late.

        A missing/null value can pass _require_value() and would be coerced
        to False by is_tracking(), so only False itself confirms. Raises
        TimeoutError if no confirmation arrives in time.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                value = self._c._get(
                    "tracking",
                    timeout=min(_TRACKING_STOP_READ_TIMEOUT_S, remaining),
                )
            except Exception as exc:  # noqa: BLE001 -- retried until deadline
                logger.debug("Tracking stop check read failed: %s", exc)
                value = None
            if time.monotonic() > deadline:
                break
            if isinstance(value, bool) and value is False:
                return
            if not isinstance(value, bool):
                logger.debug("Tracking stop check got non-Boolean value %r", value)
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        raise TimeoutError("Timed out waiting for: tracking stop")

    def park(self) -> str:
        """Park the mount; on a driver without Park, stop tracking and fold
        the arm through the Seestar's native control when one is attached.

        Some drivers (the Seestar's ALPACA driver before v1.1.2-1) answer
        Park with ALPACA error 1024 "not implemented". Leaving such a mount
        tracking through dawn is the worst outcome, so tracking is always
        stopped first and confirmed by a device read. Then, when a native
        parker is attached (:meth:``set_native_mount``), its real park runs
        (Seestar ``scope_park``, polled until ``mount.close`` is true).

        Returns ``"parked"`` when the mount really parked (ALPACA Park, or
        the native park confirmed closed), or ``"tracking_stopped"`` when only
        tracking could be stopped; ``last_park_detail`` then says why the
        real park was not possible (no native parker, firmware without
        scope_park, authentication required, timeout, ...). Raises if Park
        fails for any other reason, if the tracking fallback fails, or if
        the mount continues reporting tracking after the fallback command.
        """
        logger.info("Parking telescope…")
        self.last_park_detail = None
        try:
            self._c._put("park", timeout=180)
        except AlpacaError as exc:
            if getattr(exc, "code", None) != NOT_IMPLEMENTED:
                raise
            logger.warning(
                "Park unsupported by this driver — stopping tracking first"
            )
            stop_error: Optional[AlpacaError] = None
            try:
                self.set_tracking(False)
            except AlpacaError as exc:
                # A Seestar refuses to stop tracking that is already off
                # (1279 SET_SCOPE_SET_TRACK_STATE fail). That must not keep
                # the arm open: go by what the mount reports.
                logger.warning("Tracking stop rejected (%s); checking the mount", exc)
                stop_error = exc
            # Some drivers acknowledge the command before applying it, and
            # some report a successful PUT without changing tracking at all.
            # Do not report the fallback as successful until the device itself
            # confirms the state change.
            try:
                self._confirm_tracking_stopped()
            except TimeoutError:
                if stop_error is not None:
                    raise stop_error
                raise
            logger.info("Tracking stop confirmed by mount")
            native = getattr(self, "_native", None)
            if native is None:
                self.last_park_detail = (
                    "ALPACA Park is not implemented by this driver and no "
                    "native parker is attached; tracking stopped instead")
                return PARK_TRACKING_STOPPED
            try:
                native.park()
            except Exception as nexc:  # noqa: BLE001 -- reported, not hidden
                self.last_park_detail = (
                    f"native Seestar park failed: {nexc}; tracking stopped instead")
                logger.warning("Native Seestar park failed: %s", nexc)
                return PARK_TRACKING_STOPPED
            self._native_parked = True
            self.last_park_detail = (
                "parked through the Seestar's native control (scope_park); "
                "the mount reports its arm closed")
            logger.info("Telescope parked (native Seestar scope_park)")
            return PARK_PARKED
        self._c.wait_for(self.is_parked, timeout=180, label="park complete")
        logger.info("Telescope parked")
        return PARK_PARKED

    def unpark(self) -> None:
        """Unpark; a driver without Unpark uses the native horizon move."""
        try:
            self._c._put("unpark")
        except AlpacaError as exc:
            native = getattr(self, "_native", None)
            if getattr(exc, "code", None) != NOT_IMPLEMENTED or native is None:
                raise
            native.unpark()
        self._forget_native_park()
        logger.info("Telescope unparked")
