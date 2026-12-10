"""
The simulated observatory: one sky, one mount, one camera, a filter wheel
and a focuser, wired together, with faults and weather applied.

``Observatory`` is transport-free. ``server.py`` puts it behind the Alpaca
HTTP API; tests can also drive it directly.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from .. import skymath
from .errors import (AlpacaError, INVALID_OPERATION, INVALID_VALUE,
                     NOT_CONNECTED, SEESTAR_CAPTURE_ACTIVE)
from .faults import FaultSet
from .mount import MountModel
from .render import (CameraProfile, Conditions, PROFILES, Pointing,
                     frame_wcs_header, render_frame, sky_brightness)
from .sky import ComparisonCatalogFile, SkyModel

CAMERA_IDLE, CAMERA_WAITING, CAMERA_EXPOSING, CAMERA_READING, CAMERA_DOWNLOAD, CAMERA_ERROR = range(6)


@dataclass
class Weather:
    transparency: float = 1.0       # 1 clear .. 0 overcast
    seeing_factor: float = 1.0      # multiplies the in-focus FWHM
    sky_mag_dark: float = 19.5      # zenith sky brightness when fully dark
    cloud_period_s: float = 0.0     # >0: transparency dips on this cycle
    cloud_depth: float = 0.0        # how deep the dips go (0..1)

    def transparency_at(self, t: float) -> float:
        tr = self.transparency
        if self.cloud_period_s > 0 and self.cloud_depth > 0:
            phase = (t % self.cloud_period_s) / self.cloud_period_s
            tr *= 1.0 - self.cloud_depth * max(0.0, math.sin(2 * math.pi * phase))
        return max(0.0, min(1.0, tr))

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ObservatoryConfig:
    name: str = "Seestar S50 (TTN sim)"
    serial: str = "SIM-S50-0001"
    profile: str = "seestar_s50"
    lat: float = 31.5
    lon: float = -99.2
    elevation: float = 500.0
    seed: int = 1
    mag_limit: float = 15.5
    slew_rate_deg_s: float = 8.0
    readout_s: float = 1.0
    plant_variables: bool = True
    comparison_file: Optional[str] = None
    array_order: str = "rows"       # rows: [row][col] like the Seestar; spec: [x][y]
    filters: tuple = ("Dark", "IR Cut", "LP")
    filter_transmission: tuple = (0.0, 1.0, 0.35)
    start_filter: int = 1
    focus_max: int = 2600
    focus_best: int = 1580
    focus_start: int = 1580
    focus_steps_per_s: float = 400.0
    focus_px_per_100_steps: float = 3.0
    clock_offset_s: float = 0.0     # mount clock error at start
    min_alt_deg: float = 0.0


class Observatory:
    def __init__(self, cfg: Optional[ObservatoryConfig] = None, *, clock=time.time):
        self.cfg = cfg or ObservatoryConfig()
        self.clock = clock
        self.profile: CameraProfile = PROFILES[self.cfg.profile]
        self.lock = threading.RLock()
        self.faults = FaultSet()
        self.weather = Weather()
        self.sky = SkyModel(seed=self.cfg.seed, mag_limit=self.cfg.mag_limit + 0.5)
        self.comparisons = (ComparisonCatalogFile(self.cfg.comparison_file, self.sky)
                            if self.cfg.comparison_file else None)
        self.mount = MountModel(lat=self.cfg.lat, lon=self.cfg.lon,
                                elevation=self.cfg.elevation,
                                mount_type=self.profile.mount_type,
                                clock=clock,
                                slew_rate_deg_s=self.cfg.slew_rate_deg_s,
                                min_alt_deg=self.cfg.min_alt_deg,
                                park_axes=(0.0, 0.0) if self.profile.mount_type == "alt_az"
                                else (90.0, 0.0))
        self.mount.clock_offset_s = self.cfg.clock_offset_s
        self.camera = CameraState(self)
        self.filter_position = self.cfg.start_filter
        self.focuser = FocuserState(self)
        self.started = clock()
        self.events: list = []
        self._uncommanded_done = False

    # ── Faults that change model state ───────────────────────────────────────
    def sync_faults(self) -> None:
        """Push fault parameters into the mount and camera models."""
        f = self.faults
        po = f.get("pointing_offset")
        self.mount.axis_error = ((float(po["alt_deg"]), float(po["az_deg"]))
                                 if po else (0.0, 0.0))
        co = f.get("clock_offset")
        self.mount.clock_offset_s = (float(co["seconds"]) if co
                                     else self.cfg.clock_offset_s)
        self.mount.tracking_ignored = f.get("tracking_ignored") is not None
        pr = f.get("park_reports_fixed_coords")
        self.mount.reported_override = ((float(pr["ra_hours"]), float(pr["dec_deg"]))
                                        if pr else None)
        cd = f.get("camera_disconnected")
        if cd is not None and f.counters.get("camera_disconnected", 0) == 0:
            self.camera.connected = False

    def tick(self) -> None:
        """Time-driven faults (called on every request and by the server's timer)."""
        us = self.faults.get("uncommanded_slew")
        if us is None:
            self._uncommanded_done = False
            return
        since = self.faults.since("uncommanded_slew") or self.clock()
        if not self._uncommanded_done and self.clock() - since >= float(us["after_s"]):
            self._uncommanded_done = True
            try:
                if self.mount.at_park:
                    self.mount.unpark()
                self.mount.slew_to_radec(float(us["ra_hours"]), float(us["dec_deg"]))
                self.log("uncommanded_slew", ra_hours=us["ra_hours"], dec_deg=us["dec_deg"])
            except AlpacaError as exc:
                self.log("uncommanded_slew_failed", error=exc.message)

    def log(self, event: str, **detail) -> None:
        self.events.append({"t": round(self.clock(), 3), "event": event, **detail})
        del self.events[:-300]

    # ── Sky and conditions ───────────────────────────────────────────────────
    def sun_alt(self, t: Optional[float] = None) -> float:
        t = self.clock() if t is None else t
        return skymath.sun_alt(self.cfg.lat, self.cfg.lon,
                               datetime.fromtimestamp(t, tz=timezone.utc))

    def jd(self, t: Optional[float] = None) -> float:
        t = self.clock() if t is None else t
        return t / 86400.0 + 2440587.5

    def on_goto(self, ra_hours: float, dec_deg: float) -> None:
        """Plant a variable at a new target and record its comparison stars."""
        if not self.cfg.plant_variables:
            return
        var, new = self.sky.plant(ra_hours * 15.0, dec_deg)
        if new:
            self.log("planted_variable", **var.to_dict())
        if self.comparisons is not None:
            self.comparisons.add_field(ra_hours * 15.0, dec_deg)

    def conditions(self, exposure_s: float, light: bool, t_mid: float,
                   seed: int) -> Conditions:
        filt_t = (self.cfg.filter_transmission[self.filter_position]
                  if 0 <= self.filter_position < len(self.cfg.filter_transmission) else 1.0)
        light_on = light and self.faults.get("no_light") is None and filt_t > 0
        fwhm = self.profile.best_fwhm_px * self.weather.seeing_factor
        defocus = abs(self.focuser.position() - self.cfg.focus_best) / 100.0
        fwhm = math.hypot(fwhm, defocus * self.cfg.focus_px_per_100_steps)
        sources = []
        tra, tdec, _ = self.mount.true_pointing(t_mid)
        radius = self.profile.half_diagonal_deg + 0.5
        jd = self.jd(t_mid)
        for v in self.sky.variables_in_cone(tra, tdec, radius):
            sources.append((v.ra_deg, v.dec_deg, v.magnitude(jd)))
        return Conditions(
            exposure_s=exposure_s,
            sky_mag_arcsec2=sky_brightness(self.sun_alt(t_mid), self.weather.sky_mag_dark),
            transparency=self.weather.transparency_at(t_mid) * filt_t,
            fwhm_px=fwhm, light=light_on, sources=sources, seed=seed)

    def truth(self) -> dict:
        """Ground truth for tests and for the /sim/v1/state endpoint."""
        t = self.clock()
        return {
            "name": self.cfg.name, "serial": self.cfg.serial,
            "profile": self.profile.to_dict(),
            "time_unix": round(t, 3),
            "sun_alt_deg": round(self.sun_alt(t), 2),
            "mount": self.mount.snapshot(),
            "camera": self.camera.snapshot(),
            "filter": {"position": self.filter_position,
                       "name": self.cfg.filters[self.filter_position]
                       if 0 <= self.filter_position < len(self.cfg.filters) else None},
            "focuser": self.focuser.snapshot(),
            "weather": self.weather.to_dict(),
            "faults": self.faults.active(),
            "sky": self.sky.describe(),
            "variables": [v.to_dict() | {"mag_now": round(v.magnitude(self.jd(t)), 4)}
                          for v in self.sky.variables],
            "events": self.events[-40:],
        }


class FocuserState:
    def __init__(self, obs: Observatory):
        self.obs = obs
        self._from = obs.cfg.focus_start
        self._to = obs.cfg.focus_start
        self._t0 = obs.clock()

    def _duration(self) -> float:
        return abs(self._to - self._from) / max(self.obs.cfg.focus_steps_per_s, 1e-6)

    def position(self) -> int:
        dt = self.obs.clock() - self._t0
        d = self._duration()
        if dt >= d or d == 0:
            return int(self._to)
        return int(round(self._from + (self._to - self._from) * dt / d))

    def is_moving(self) -> bool:
        return self.obs.clock() - self._t0 < self._duration()

    def move(self, position: int) -> None:
        if not 0 <= position <= self.obs.cfg.focus_max:
            raise AlpacaError(INVALID_VALUE,
                              f"Focuser position {position} outside 0..{self.obs.cfg.focus_max}")
        here = self.position()
        self._from, self._to, self._t0 = here, int(position), self.obs.clock()

    def halt(self) -> None:
        here = self.position()
        self._from = self._to = here

    def snapshot(self) -> dict:
        return {"position": self.position(), "moving": self.is_moving(),
                "best": self.obs.cfg.focus_best}


class CameraState:
    """Exposure state machine; renders the frame in a background thread."""

    def __init__(self, obs: Observatory):
        self.obs = obs
        self.lock = threading.RLock()
        self.connected = False
        self.state = CAMERA_IDLE
        self.bin_x = self.bin_y = 1
        self.start_x = self.start_y = 0
        self.num_x, self.num_y = obs.profile.width, obs.profile.height
        self.gain = 80
        self.offset = 20
        self.exposure_s = 0.0
        self.light = True
        self.t_start = 0.0
        self.t_end = 0.0
        self.t_ready = 0.0
        self.t_last_done = 0.0
        self.image: Optional[np.ndarray] = None
        self.image_json: Optional[bytes] = None
        self.image_meta: dict = {}
        self.frames = 0
        self._job = 0
        self._latch = False

    # ── Exposure ─────────────────────────────────────────────────────────────
    def start(self, duration: float, light: bool) -> None:
        obs = self.obs
        with self.lock:
            if not self.connected:
                raise AlpacaError(NOT_CONNECTED, "Camera is not connected")
            if duration < 0 or duration > obs.profile.max_exposure_s:
                raise AlpacaError(INVALID_VALUE,
                                  f"Duration {duration} outside 0..{obs.profile.max_exposure_s}")
            if self.state in (CAMERA_EXPOSING, CAMERA_READING, CAMERA_DOWNLOAD):
                raise AlpacaError(INVALID_OPERATION, "Camera is busy with an exposure")
            ca = obs.faults.get("capture_active")
            if (ca is not None and self._latch
                    and obs.clock() - self.t_last_done < float(ca["window_s"])):
                obs.log("fault_capture_active")
                raise AlpacaError(SEESTAR_CAPTURE_ACTIVE, "capture is active")
            self._job += 1
            job = self._job
            self.exposure_s = float(duration)
            self.light = bool(light)
            self.t_start = obs.clock()
            self.t_end = self.t_start + self.exposure_s
            self.t_ready = 0.0
            self.state = CAMERA_EXPOSING
            self.image = None
            self.image_json = None
        threading.Thread(target=self._run, args=(job,), daemon=True,
                         name=f"sim-exposure-{job}").start()

    def _run(self, job: int) -> None:
        obs = self.obs
        n = int(min(24, max(2, self.exposure_s / 0.5)))
        times = [self.t_start + (i + 0.5) * self.exposure_s / n for i in range(n)]
        samples = []
        for t in times:
            while obs.clock() < t:
                if self._job != job:
                    return
                time.sleep(min(0.05, max(0.0, t - obs.clock())))
            samples.append((t, obs.mount.true_pointing(t)))
        while obs.clock() < self.t_end:
            if self._job != job:
                return
            time.sleep(0.02)
        with self.lock:
            if self._job != job:
                return
            self.state = CAMERA_READING
        t_mid = 0.5 * (self.t_start + self.t_end)
        pointings = [Pointing(*p) for _, p in samples]
        mid = pointings[len(pointings) // 2]
        ra0, dec0, roll0 = mid.ra_deg, mid.dec_deg, mid.roll_deg
        spread = max(skymath.angular_separation_deg(p.ra_deg, p.dec_deg, ra0, dec0)
                     for p in pointings)
        radius = obs.profile.half_diagonal_deg + spread + 0.05
        stars = obs.sky.stars_in_cone(ra0, dec0, radius)
        seed = int.from_bytes(hashlib.sha256(
            f"{obs.cfg.seed}:{obs.cfg.serial}:{job}:{self.t_start:.3f}".encode()).digest()[:6], "big")
        cond = obs.conditions(self.exposure_s, self.light, t_mid, seed)
        roi = None
        if (self.start_x, self.start_y, self.num_x, self.num_y) != (
                0, 0, obs.profile.width // self.bin_x, obs.profile.height // self.bin_y):
            roi = (self.start_x, self.start_y, self.num_x, self.num_y)
        img = render_frame(obs.profile, pointings, stars, cond,
                           bin_x=self.bin_x, bin_y=self.bin_y, roi=roi)
        h, w = img.shape
        meta = {
            "job": job, "t_start": self.t_start, "exposure_s": self.exposure_s,
            "true_center": {"ra_deg": ra0, "dec_deg": dec0, "roll_deg": roll0},
            "trail_deg": spread, "fwhm_px": cond.fwhm_px,
            "sky_mag_arcsec2": cond.sky_mag_arcsec2,
            "transparency": cond.transparency, "light": cond.light,
            "wcs": frame_wcs_header(ra0, dec0, roll0,
                                    obs.profile.scale_deg * self.bin_x, w, h)
            if roi is None else None,
            "shape": [h, w],
        }
        readout_left = self.t_end + obs.cfg.readout_s - obs.clock()
        if readout_left > 0:
            time.sleep(readout_left)
        with self.lock:
            if self._job != job:
                return
            self.image = np.rint(img).astype(np.uint16)
            self.image_meta = meta
            self.t_ready = obs.clock()
            self.t_last_done = self.t_ready
            self._latch = True
            self.frames += 1
            self.state = CAMERA_IDLE
        obs.log("frame_ready", job=job, exposure_s=self.exposure_s,
                trail_deg=round(spread, 5), light=cond.light)
        ja = obs.faults.get("jump_after_readout")
        if ja is not None:
            obs.mount.jump_to(float(ja["ra_hours"]) * 15.0, float(ja["dec_deg"]))
            obs.log("fault_jump_after_readout")

    def abort(self) -> None:
        with self.lock:
            self._job += 1
            self.state = CAMERA_IDLE
            self._latch = False
            self.t_end = 0.0

    # ── Reported state ───────────────────────────────────────────────────────
    def camera_state(self) -> int:
        with self.lock:
            race = self.obs.faults.get("imageready_race")
            if race is not None:
                # #128: ImageReady is already true here, but the camera still
                # says it is exposing, through readout and for delay_s after.
                if self.state == CAMERA_READING:
                    return CAMERA_EXPOSING
                if (self.image is not None
                        and self.obs.clock() - self.t_ready < float(race["delay_s"])):
                    return CAMERA_EXPOSING
            return self.state

    def image_ready(self) -> bool:
        with self.lock:
            if self.image is not None:
                return True
            race = self.obs.faults.get("imageready_race")
            return (race is not None and self.state == CAMERA_READING)

    def image_body(self) -> bytes:
        """The JSON ``Value`` for imagearray, cached per frame."""
        with self.lock:
            race = self.obs.faults.get("imageready_race")
            if self.image is None or (race is not None and self.obs.clock() - self.t_ready
                                      < float(race["delay_s"])):
                raise AlpacaError(INVALID_OPERATION, "no image available")
            if self.image_json is not None:
                return self.image_json
            img = self.image
            tr = self.obs.faults.get("truncated_image")
            if tr is not None:
                img = img[:int(tr["rows"])]
            if self.obs.cfg.array_order == "spec":
                img = img.T
            rows = [",".join(map(str, r)) for r in img.tolist()]
            self.image_json = ("[[" + "],[".join(rows) + "]]").encode()
            return self.image_json

    def snapshot(self) -> dict:
        with self.lock:
            return {"connected": self.connected, "state": self.camera_state(),
                    "frames": self.frames, "bin": [self.bin_x, self.bin_y],
                    "exposure_s": self.exposure_s,
                    "last_frame": {k: v for k, v in self.image_meta.items() if k != "wcs"}
                    if self.image_meta else None}


def frame_truth_json(obs: Observatory) -> str:
    return json.dumps(obs.camera.image_meta, default=float)
