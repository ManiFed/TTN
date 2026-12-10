"""
Named faults that reproduce what the real Seestar has done on real nights.

Each fault has an id, a one-line description, the issue it comes from and
default parameters. Turn one on from the command line::

    python -m sim observatory --fault pointing_offset:az_deg=30
    python -m sim observatory --scenario starfront_2026_10_05

or at runtime through the control API (``POST /sim/v1/faults``), which is
how a test or an agent session sets up a bad night before it starts.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class FaultSpec:
    name: str
    summary: str
    issue: str = ""
    defaults: dict = field(default_factory=dict)


CATALOG = {s.name: s for s in [
    FaultSpec("pointing_offset",
              "The axes are misaligned: gotos report the target but land "
              "alt_deg/az_deg away. A plate solve plus sync recovers it nearby.",
              "#148", {"alt_deg": 0.0, "az_deg": 30.0}),
    FaultSpec("clock_offset",
              "The mount's clock is wrong by `seconds`, so every goto lands "
              "off by the sidereal angle (2 h is 30°).",
              "#148", {"seconds": 7200.0}),
    FaultSpec("tracking_ignored",
              "The mount reports tracking: true but the axes stand still, so "
              "stars trail at the sidereal rate.",
              "#149"),
    FaultSpec("jump_after_readout",
              "After a frame is read out, the mount jumps to a stale position "
              "(the 20.22h +38.4 seen on 2026-09-14).",
              "#120, #131", {"ra_hours": 20.2183, "dec_deg": 38.4339}),
    FaultSpec("capture_active",
              "StartExposure within `window_s` of the last frame fails with "
              "error 1279 'capture is active' unless AbortExposure clears it.",
              "#133", {"window_s": 5.0}),
    FaultSpec("imageready_race",
              "ImageReady turns true while the camera still says EXPOSING, and "
              "imagearray says 'no image available' for `delay_s`.",
              "#128", {"delay_s": 1.5}),
    FaultSpec("truncated_image",
              "imagearray returns only the first `rows` rows of the frame.",
              "#120", {"rows": 590}),
    FaultSpec("no_light",
              "No light reaches the sensor (arm or cover closed): frames hold "
              "bias, noise and the fixed hot pixels, and no stars.",
              "#202"),
    FaultSpec("park_not_implemented",
              "Park returns error 1024 'Method Park not implemented in this "
              "driver', as the Seestar's Alpaca driver does.",
              "#203"),
    FaultSpec("park_reports_fixed_coords",
              "While parked, the mount reports a fixed RA/Dec instead of where "
              "the arm points.",
              "", {"ra_hours": 1.03, "dec_deg": 61.0}),
    FaultSpec("camera_disconnected",
              "The camera starts disconnected and its next `failures` connects "
              "fail with error 1031 while the telescope is fine.",
              "#210", {"failures": 3}),
    FaultSpec("sync_invalid_operation",
              "SyncToCoordinates fails with error 1035 InvalidOperation.",
              "#148"),
    FaultSpec("slew_never_finishes",
              "Slewing stays true after a goto until AbortSlew.",
              ""),
    FaultSpec("uncommanded_slew",
              "`after_s` seconds after the fault is turned on, the mount slews "
              "on its own to ra_hours/dec_deg and keeps tracking.",
              "#135", {"after_s": 30.0, "ra_hours": 15.9917, "dec_deg": 25.92}),
    FaultSpec("network_drop",
              "For `seconds`, every Alpaca request hangs and then gets its "
              "connection closed, as on a flaky Wi-Fi link.",
              "#131", {"seconds": 20.0}),
    FaultSpec("http_errors",
              "A share `rate` of Alpaca requests get HTTP 500.",
              "", {"rate": 0.1}),
    FaultSpec("solver_no_solution",
              "The fake ASTAP always answers 'No solution found!'.",
              "#148, #202"),
    FaultSpec("solver_timeout",
              "The fake ASTAP hangs for `seconds` and then fails.",
              "#202", {"seconds": 95.0}),
]}


SCENARIOS = {
    "starfront_2026_10_05": {
        "summary": "Gotos land about 30° off target and hinted solves fail; "
                   "centering then hits error 1035 (#148).",
        "faults": {"pointing_offset": {"alt_deg": 12.0, "az_deg": 28.0},
                   "sync_invalid_operation": {}},
    },
    "starfront_2026_11_12": {
        "summary": "Tracking reports true but stars trail (#149).",
        "faults": {"tracking_ignored": {}},
    },
    "starfront_2026_09_16": {
        "summary": "Capture-active 1279s, the ImageReady race and mid-run "
                   "jumps to a stale position (#131, #133).",
        "faults": {"capture_active": {}, "imageready_race": {},
                   "jump_after_readout": {}},
    },
    "starfront_2026_12_06": {
        "summary": "Every frame blank: no light reaches the sensor (#202).",
        "faults": {"no_light": {}},
    },
    "seestar_stock": {
        "summary": "A healthy Seestar with its documented quirks: no Park "
                   "(#203) and fixed coordinates while parked.",
        "faults": {"park_not_implemented": {}, "park_reports_fixed_coords": {}},
    },
}


def parse_fault_arg(text: str) -> tuple:
    """``name:key=val,key=val`` → (name, params)."""
    name, _, rest = text.partition(":")
    name = name.strip()
    if name not in CATALOG:
        raise ValueError(f"unknown fault {name!r}; known: {', '.join(sorted(CATALOG))}")
    params = {}
    for part in filter(None, (p.strip() for p in rest.split(","))):
        k, _, v = part.partition("=")
        try:
            params[k.strip()] = float(v)
        except ValueError:
            params[k.strip()] = v.strip()
    return name, params


class FaultSet:
    """The faults currently on, with their parameters and per-fault state."""

    def __init__(self):
        self.lock = threading.Lock()
        self._on: dict = {}
        self._since: dict = {}
        self.counters: dict = {}

    def enable(self, name: str, **params) -> dict:
        if name not in CATALOG:
            raise KeyError(name)
        merged = dict(CATALOG[name].defaults)
        merged.update(params)
        with self.lock:
            self._on[name] = merged
            self._since[name] = time.time()
            self.counters.pop(name, None)
        return merged

    def disable(self, name: str) -> bool:
        with self.lock:
            self._since.pop(name, None)
            self.counters.pop(name, None)
            return self._on.pop(name, None) is not None

    def clear(self) -> None:
        with self.lock:
            self._on.clear()
            self._since.clear()
            self.counters.clear()

    def get(self, name: str) -> Optional[dict]:
        with self.lock:
            p = self._on.get(name)
            return None if p is None else dict(p)

    def since(self, name: str) -> Optional[float]:
        with self.lock:
            return self._since.get(name)

    def bump(self, name: str) -> int:
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + 1
            return self.counters[name]

    def active(self) -> dict:
        with self.lock:
            return {k: dict(v) for k, v in self._on.items()}

    def apply_scenario(self, name: str) -> None:
        if name not in SCENARIOS:
            raise KeyError(name)
        for fault, params in SCENARIOS[name]["faults"].items():
            self.enable(fault, **params)


def catalog_json() -> dict:
    return {
        "faults": [{"name": s.name, "summary": s.summary, "issue": s.issue,
                    "defaults": s.defaults} for s in CATALOG.values()],
        "scenarios": [{"name": k, "summary": v["summary"], "faults": v["faults"]}
                      for k, v in SCENARIOS.items()],
    }
