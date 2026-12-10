"""
The simulated mount.

The model separates what the mount *believes* from what is *true*, because
that gap is where the real Seestar failures live:

* The mount converts RA/Dec to axis angles with its **own** site and clock
  (``believed_lat``/``believed_lon``/``clock_offset_s``). A Seestar whose
  clock is two hours off points 30° away from the target while reporting the
  target's coordinates (issue #148).
* The axes can be physically misaligned from where the encoders say they are
  (``axis_error``): a bad level or a wrong north reference.
* A sync (``synctocoordinates``) teaches the mount a local correction, so a
  plate-solve-and-sync recovers the target nearby but not across the sky.
* Tracking keeps the mount's own idea of the target fixed. The
  ``tracking_ignored`` fault (issue #149) leaves the axes frozen while the
  mount still reports ``tracking: true``.

The camera asks :meth:`MountModel.true_pointing` where the optical axis
really was during an exposure, so a mount that drifts draws trails.

Axis pairs are (alt, az) for an alt-az mount and (dec, ha) for an equatorial
one; both are in degrees and the second axis wraps at 360.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from .. import skymath
from .errors import (AlpacaError, INVALID_OPERATION, INVALID_VALUE,
                     INVALID_WHILE_PARKED)

SIDEREAL_RATE_DEG_S = 360.0 / 86164.0905


def _dt(unix: float) -> datetime:
    return datetime.fromtimestamp(unix, tz=timezone.utc)


def _wrap180(x: float) -> float:
    return (x + 180.0) % 360.0 - 180.0


def radec_to_axes(ra_deg: float, dec_deg: float, lat: float, lon: float,
                  unix: float, mount_type: str) -> tuple:
    if mount_type == "equatorial":
        ha = (skymath.lst_deg(_dt(unix), lon) - ra_deg) % 360.0
        return dec_deg, ha
    return skymath.altaz(ra_deg, dec_deg, lat, lon, _dt(unix))


def axes_to_radec(a1: float, a2: float, lat: float, lon: float,
                  unix: float, mount_type: str) -> tuple:
    lst = skymath.lst_deg(_dt(unix), lon)
    if mount_type == "equatorial":
        return (lst - a2) % 360.0, max(-90.0, min(90.0, a1))
    alt, az = math.radians(a1), math.radians(a2)
    phi = math.radians(lat)
    sin_dec = math.sin(alt) * math.sin(phi) + math.cos(alt) * math.cos(phi) * math.cos(az)
    sin_dec = max(-1.0, min(1.0, sin_dec))
    dec = math.asin(sin_dec)
    y = -math.sin(az) * math.cos(alt)
    x = math.sin(alt) * math.cos(phi) - math.cos(alt) * math.sin(phi) * math.cos(az)
    ha = math.degrees(math.atan2(y, x))
    return (lst - ha) % 360.0, math.degrees(dec)


def parallactic_angle_deg(ra_deg: float, dec_deg: float, lat: float,
                          lon: float, unix: float) -> float:
    ha = math.radians(skymath.lst_deg(_dt(unix), lon) - ra_deg)
    dec, phi = math.radians(dec_deg), math.radians(lat)
    return math.degrees(math.atan2(math.sin(ha),
                                   math.tan(phi) * math.cos(dec)
                                   - math.sin(dec) * math.cos(ha)))


@dataclass
class _Segment:
    """What the axes are doing from ``t0`` on."""
    kind: str                     # hold | track | slew | move
    t0: float
    start: tuple = (0.0, 0.0)     # axes at t0
    end: tuple = (0.0, 0.0)       # slew destination
    t1: float = 0.0               # slew end
    then: str = "hold"            # after a slew: hold | track
    rates: tuple = (0.0, 0.0)     # move: deg/s per axis


class MountModel:
    def __init__(self, *, lat: float, lon: float, elevation: float = 0.0,
                 mount_type: str = "alt_az",
                 clock: Callable[[], float] = time.time,
                 slew_rate_deg_s: float = 8.0, settle_s: float = 1.0,
                 park_axes: tuple = (0.0, 0.0), min_alt_deg: float = 0.0,
                 camera_angle_deg: float = 0.0):
        self.lock = threading.RLock()
        self.clock = clock
        self.mount_type = mount_type
        # Truth.
        self.lat, self.lon, self.elevation = lat, lon, elevation
        self.axis_error = (0.0, 0.0)          # physical minus encoder
        # Belief.
        self.believed_lat, self.believed_lon = lat, lon
        self.believed_elevation = elevation
        self.clock_offset_s = 0.0
        self.correction = (0.0, 0.0)          # learned by syncs
        # Motion.
        self.slew_rate = float(slew_rate_deg_s)
        self.settle_s = float(settle_s)
        self.park_axes = tuple(park_axes)
        self.min_alt = float(min_alt_deg)
        self.camera_angle = float(camera_angle_deg)
        self.connected = False
        self.tracking = False
        self.at_park = True
        self.target: Optional[tuple] = None   # (ra_deg, dec_deg) as believed
        self.tracking_ignored = False         # fault, issue #149
        self.reported_override: Optional[tuple] = None   # (ra_h, dec) while parked
        self.history: list = []               # (unix, event, detail) for tests
        self._seg = _Segment("hold", clock(), start=self.park_axes)

    # ── Belief helpers ───────────────────────────────────────────────────────
    def _now(self) -> float:
        return self.clock()

    def _believed_t(self, t: float) -> float:
        return t + self.clock_offset_s

    def believed_axes_for(self, ra_deg: float, dec_deg: float, t: float) -> tuple:
        a1, a2 = radec_to_axes(ra_deg, dec_deg, self.believed_lat,
                               self.believed_lon, self._believed_t(t),
                               self.mount_type)
        return a1 - self.correction[0], (a2 - self.correction[1]) % 360.0

    def _log(self, event: str, **detail) -> None:
        self.history.append((self._now(), event, detail))
        del self.history[:-200]

    # ── Axes over time ───────────────────────────────────────────────────────
    def _axes_at(self, t: float, seg: Optional[_Segment] = None) -> tuple:
        seg = seg or self._seg
        if seg.kind == "hold":
            return seg.start
        if seg.kind == "track":
            if self.tracking_ignored or self.target is None:
                return seg.start
            return self.believed_axes_for(self.target[0], self.target[1], t)
        if seg.kind == "move":
            dt = t - seg.t0
            a1 = max(-90.0, min(90.0, seg.start[0] + seg.rates[0] * dt))
            return a1, (seg.start[1] + seg.rates[1] * dt) % 360.0
        # slew
        if t >= seg.t1:
            # A goto that ends in tracking follows the sky from the moment it
            # arrives, whether or not anyone has polled Slewing since.
            if seg.then == "track" and not self.tracking_ignored and self.target is not None:
                return self.believed_axes_for(self.target[0], self.target[1], t)
            return seg.end
        f = (t - seg.t0) / max(seg.t1 - seg.t0, 1e-9)
        d2 = _wrap180(seg.end[1] - seg.start[1])
        return (seg.start[0] + f * (seg.end[0] - seg.start[0]),
                (seg.start[1] + f * d2) % 360.0)

    def _anchor_target(self, here: tuple, t: float) -> None:
        """Make the sky position under the axes ``here`` the tracked target,
        so starting to track holds the field where it is."""
        ra, dec = axes_to_radec(here[0] + self.correction[0],
                                here[1] + self.correction[1],
                                self.believed_lat, self.believed_lon,
                                self._believed_t(t), self.mount_type)
        self.target = (ra, dec)

    def _advance(self) -> None:
        """Finish a slew whose time is up."""
        seg = self._seg
        t = self._now()
        if seg.kind == "slew" and t >= seg.t1 + self.settle_s:
            if seg.then == "track":
                self._seg = _Segment("track", seg.t1, start=seg.end)
            else:
                self._seg = _Segment("hold", seg.t1, start=seg.end)
            self._log("slew_done")

    def encoder_axes(self, t: Optional[float] = None) -> tuple:
        with self.lock:
            self._advance()
            return self._axes_at(self._now() if t is None else t)

    # ── State the Alpaca layer reports ───────────────────────────────────────
    @property
    def slewing(self) -> bool:
        with self.lock:
            self._advance()
            return self._seg.kind in ("slew", "move")

    def reported_radec(self) -> tuple:
        """(ra_hours, dec_deg) as the mount reports them."""
        with self.lock:
            if self.at_park and self.reported_override is not None:
                return self.reported_override
            t = self._now()
            e = self.encoder_axes()
            a1, a2 = e[0] + self.correction[0], e[1] + self.correction[1]
            ra, dec = axes_to_radec(a1, a2, self.believed_lat,
                                    self.believed_lon, self._believed_t(t),
                                    self.mount_type)
            return ra / 15.0, dec

    def reported_altaz(self) -> tuple:
        with self.lock:
            ra_h, dec = self.reported_radec()
            t = self._believed_t(self._now())
            return skymath.altaz(ra_h * 15.0, dec, self.believed_lat,
                                 self.believed_lon, _dt(t))

    def true_pointing(self, t: Optional[float] = None) -> tuple:
        """(ra_deg, dec_deg, roll_deg) of the real optical axis at ``t``."""
        with self.lock:
            self._advance()
            t = self._now() if t is None else t
            e = self._axes_at(t)
            a1 = e[0] + self.axis_error[0]
            a2 = e[1] + self.axis_error[1]
            ra, dec = axes_to_radec(a1, a2, self.lat, self.lon, t,
                                    self.mount_type)
            if self.mount_type == "equatorial":
                roll = self.camera_angle
            else:
                roll = parallactic_angle_deg(ra, dec, self.lat, self.lon, t) + self.camera_angle
            return ra, dec, roll

    def true_altaz(self, t: Optional[float] = None) -> tuple:
        ra, dec, _ = self.true_pointing(t)
        t = self._now() if t is None else t
        return skymath.altaz(ra, dec, self.lat, self.lon, _dt(t))

    # ── Commands ─────────────────────────────────────────────────────────────
    def _require_unparked(self, what: str) -> None:
        if self.at_park:
            raise AlpacaError(INVALID_WHILE_PARKED, f"{what} is invalid while parked")

    def _start_slew(self, end: tuple, then: str, *, start: Optional[tuple] = None,
                    t: Optional[float] = None) -> float:
        t = self._now() if t is None else t
        start = self._axes_at(t) if start is None else start
        d1 = abs(end[0] - start[0])
        d2 = abs(_wrap180(end[1] - start[1]))
        duration = max(d1, d2) / max(self.slew_rate, 1e-6)
        if then == "track" and self.target is not None:
            # Aim where the target will be when the slew ends.
            end = self.believed_axes_for(self.target[0], self.target[1], t + duration)
        self._seg = _Segment("slew", t, start=start, end=end, t1=t + duration, then=then)
        return duration

    def slew_to_radec(self, ra_hours: float, dec_deg: float) -> float:
        with self.lock:
            self._require_unparked("SlewToCoordinates")
            if not (0.0 <= ra_hours < 24.0) or not (-90.0 <= dec_deg <= 90.0):
                raise AlpacaError(INVALID_VALUE,
                                  f"Invalid coordinates RA={ra_hours} Dec={dec_deg}")
            ra_deg = ra_hours * 15.0
            t = self._believed_t(self._now())
            alt, _ = skymath.altaz(ra_deg, dec_deg, self.believed_lat,
                                   self.believed_lon, _dt(t))
            if alt < self.min_alt:
                raise AlpacaError(INVALID_VALUE,
                                  f"Target is below the horizon (alt {alt:.1f}°)")
            # Where the axes are now, worked out from the OLD target: a mount
            # that was tracking follows its target, so setting the new one
            # first made every goto from tracking start at its own end and
            # finish at once.
            t = self._now()
            start = self._axes_at(t)
            self.target = (ra_deg, dec_deg)
            end = self.believed_axes_for(ra_deg, dec_deg, t)
            then = "track" if self.tracking or self.mount_type == "alt_az" else "hold"
            if self.mount_type == "alt_az":
                self.tracking = True     # the Seestar starts tracking on a goto
            d = self._start_slew(end, then, start=start, t=t)
            self._log("slew", ra_h=ra_hours, dec=dec_deg, duration=round(d, 2))
            return d

    def slew_to_altaz(self, alt: float, az: float) -> float:
        with self.lock:
            self._require_unparked("SlewToAltAz")
            if self.tracking:
                raise AlpacaError(INVALID_OPERATION,
                                  "SlewToAltAz is invalid while tracking")
            if self.mount_type == "equatorial":
                t = self._believed_t(self._now())
                ra, dec = axes_to_radec(alt, az, self.believed_lat,
                                        self.believed_lon, t, "alt_az")
                end = self.believed_axes_for(ra, dec, self._now())
            else:
                end = (alt - self.correction[0], (az - self.correction[1]) % 360.0)
            self.target = None
            d = self._start_slew(end, "hold")
            self._log("slew_altaz", alt=alt, az=az)
            return d

    def abort_slew(self) -> None:
        with self.lock:
            t = self._now()
            here = self._axes_at(t)
            kind = "track" if self.tracking and self.target else "hold"
            if kind == "track":
                # Stop where the axes are and track that, not the old goal.
                self._anchor_target(here, t)
            self._seg = _Segment(kind, t, start=here)
            self._log("abort_slew")

    def move_axis(self, axis: int, rate_deg_s: float) -> None:
        with self.lock:
            self._require_unparked("MoveAxis")
            if axis not in (0, 1):
                raise AlpacaError(INVALID_VALUE, f"Invalid axis {axis}")
            t = self._now()
            here = self._axes_at(t)
            if rate_deg_s == 0:
                kind = "track" if self.tracking and self.target else "hold"
                if kind == "track":
                    # Re-anchor the target where the axes stopped.
                    self._anchor_target(here, t)
                self._seg = _Segment(kind, t, start=here)
                return
            # Axis 0 is the primary (az / RA), 1 the secondary (alt / Dec).
            rates = (0.0, rate_deg_s) if axis == 0 else (rate_deg_s, 0.0)
            self._seg = _Segment("move", t, start=here, rates=rates)

    def sync(self, ra_hours: float, dec_deg: float) -> None:
        with self.lock:
            self._require_unparked("SyncToCoordinates")
            t = self._now()
            enc = self._axes_at(t)
            want = radec_to_axes(ra_hours * 15.0, dec_deg, self.believed_lat,
                                 self.believed_lon, self._believed_t(t),
                                 self.mount_type)
            self.correction = (want[0] - enc[0], _wrap180(want[1] - enc[1]))
            if self.target is not None:
                self.target = (ra_hours * 15.0, dec_deg)
            if self._seg.kind == "track":
                self._seg = _Segment("track", t, start=enc)
            self._log("sync", ra_h=ra_hours, dec=dec_deg,
                      correction=[round(c, 4) for c in self.correction])

    def set_tracking(self, on: bool) -> None:
        with self.lock:
            if on:
                self._require_unparked("Tracking")
            self._advance()
            t = self._now()
            here = self._axes_at(t)
            if on and (self.target is None or self._seg.kind == "hold"):
                # Turning tracking on holds today's field; it never swings
                # back to an earlier goto's target.
                self._anchor_target(here, t)
            self.tracking = bool(on)
            if self._seg.kind in ("hold", "track"):
                self._seg = _Segment("track" if on else "hold", t, start=here)
            elif self._seg.kind == "slew":
                self._seg.then = "track" if on else "hold"

    def park(self) -> float:
        with self.lock:
            self.tracking = False
            self.target = None
            d = self._start_slew(self.park_axes, "hold")
            self.at_park = True
            self._log("park")
            return d

    def unpark(self) -> None:
        with self.lock:
            self.at_park = False
            self._log("unpark")

    def jump_to(self, ra_deg: float, dec_deg: float) -> None:
        """Instantly move the real axes (a fault: issue #120/#131 jumps)."""
        with self.lock:
            t = self._now()
            enc = self.believed_axes_for(ra_deg, dec_deg, t)
            self._seg = _Segment("hold", t, start=enc)
            self._log("jump", ra=ra_deg, dec=dec_deg)

    def snapshot(self) -> dict:
        with self.lock:
            ra_h, dec = self.reported_radec()
            tra, tdec, roll = self.true_pointing()
            talt, taz = self.true_altaz()
            err = None
            if self.target is not None:
                err = skymath.angular_separation_deg(tra, tdec, *self.target)
            return {
                "mount_type": self.mount_type,
                "connected": self.connected,
                "tracking": self.tracking,
                "tracking_really": (self.tracking and not self.tracking_ignored
                                    and self._seg.kind in ("track", "slew")),
                "slewing": self.slewing,
                "at_park": self.at_park,
                "reported": {"ra_hours": round(ra_h, 6), "dec_deg": round(dec, 5)},
                "true": {"ra_deg": round(tra, 5), "dec_deg": round(tdec, 5),
                         "alt_deg": round(talt, 3), "az_deg": round(taz, 3),
                         "roll_deg": round(roll, 3)},
                "target": (None if self.target is None else
                           {"ra_hours": round(self.target[0] / 15.0, 6),
                            "dec_deg": round(self.target[1], 5)}),
                "true_error_deg": None if err is None else round(err, 4),
                "site": {"lat": self.lat, "lon": self.lon, "elevation": self.elevation},
                "believed_site": {"lat": self.believed_lat, "lon": self.believed_lon},
                "clock_offset_s": self.clock_offset_s,
                "axis_error_deg": list(self.axis_error),
                "sync_correction_deg": [round(c, 5) for c in self.correction],
            }
