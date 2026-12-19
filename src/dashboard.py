#!/usr/bin/env python3
"""
NODE v1 — background telescope agent (ALPACA control + cloud sync).

The desktop app (TelescopeNet.app) is the control surface; this exposes a
local JSON API on 127.0.0.1 for it to talk to.

Run:  python dashboard.py
"""

import sys
sys.path.insert(0, str(__import__('pathlib').Path(__file__).parent.parent))

import base64
import collections
import copy
import io
import json
import logging
import math
import os
import pathlib
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import yaml
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context
from werkzeug.utils import safe_join

from pyongc.ongc import listObjects as _ongc_list
from alpaca.client import AlpacaError, NOT_IMPLEMENTED
from alpaca.discovery import discover_servers
import src.science_preload  # noqa: F401  (must precede any thread; #238)
from alpaca.safety_manager import SafetyManager, is_twilight_stop_reason
from alpaca.telescope import Telescope, PARK_PARKED, CLOCK_TOLERANCE_S
from alpaca.camera import Camera, ExposureCancelled
from alpaca.focuser import Focuser
from alpaca.filterwheel import FilterWheel
from alpaca.autofocus import autofocus_device, AutofocusCancelled, AutofocusError
from alpaca.covercalibrator import CoverCalibrator
from src.blank_frame import inspect_frame
from src.image_watcher import ImageWatcher
from src.photometry import run_pipeline as _run_photometry
from src.photometry import run_survey_pipeline as _run_survey_pipeline
from src.aavso_submission import submit as _aavso_submit, preflight as _aavso_preflight
from src.fits_export import export_enhanced_fits as _export_fits
from src.geolocation import enrich_config_with_location
from src.config_patch import apply_config_patch
from src.config_secrets import redact_text, restore, restore_text
from telescope_mcp.redact import redact
from src.telescope_specs import enrich_config_with_telescope
from src.stacking import LiveStacker
from src.cloud_communicator import CloudCommunicator
from src import telemetry as _telemetry
from src.node_supervisor import NodeSupervisor
from src import setup_assistant
from src.commissioning import CommissioningManager
from src import seestar_smb
from src.atomic_write import atomic_write_text
from src.control_lock import (CLIENT_HEADER, INVALID_CLIENT_MESSAGE,
                              ControlLock, InvalidClient, normalise_client)


app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}


@app.before_request
def _reject_cross_origin():
    """Block DNS-rebinding and browser CSRF against this local control API.

    The agent binds to 127.0.0.1, but a malicious web page can still reach it:
    via DNS rebinding (a hostname that resolves to 127.0.0.1 — caught by the
    Host check) or via a cross-origin form/fetch POST (the browser sends it
    with an Origin header — caught by the Origin check).  A native desktop app
    or curl sends neither a foreign Host nor an Origin, so it is unaffected.
    Commands here move a physical telescope; this must not be scriptable from
    a web page.
    """
    host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
    if host and host not in {h.strip("[]") for h in _LOCAL_HOSTNAMES}:
        return jsonify({"error": "forbidden host"}), 403
    origin = request.headers.get("Origin", "")
    if origin:
        try:
            from urllib.parse import urlsplit
            o_host = (urlsplit(origin).hostname or "").lower()
        except ValueError:
            o_host = ""
        if o_host not in _LOCAL_HOSTNAMES:
            return jsonify({"error": "cross-origin request rejected"}), 403


#: One driver at a time (src/control_lock.py). Registered after the origin
#: check, so a refused cross-origin request never touches the lock.
_control_lock = ControlLock()


def _bad_client_response():
    """400 for an unusable client name, with a fixed message."""
    return jsonify({"error": INVALID_CLIENT_MESSAGE, "code": "bad_client"}), 400


def _request_client() -> str:
    """The name the caller gave in X-Telescope-Client ("" for none)."""
    return normalise_client(request.headers.get(CLIENT_HEADER))


@app.before_request
def _enforce_control_lock():
    """Refuse a request that would drive the scope while another client holds
    the control lock. Reads and stops always go through."""
    try:
        client = _request_client()
    except InvalidClient:
        return _bad_client_response()
    refusal = _control_lock.check(request.method, request.path, client)
    if refusal is not None:
        logger.warning("Refused %s %s from %s: control lock held by '%s'",
                       request.method, request.path,
                       client or "an unnamed client",
                       refusal["control_lock"].get("holder"))
        return jsonify(refusal), 423
    return None


@app.route("/api/control", methods=["GET"])
def api_control_status():
    """Who holds the control lock, if anyone, and when it runs out."""
    try:
        client = _request_client()
    except InvalidClient:
        return _bad_client_response()
    return jsonify(_control_lock.status(client))


@app.route("/api/control/acquire", methods=["POST"])
def api_control_acquire():
    """Take the control lock, or renew it. Body: {ttl_s?, label?}.

    423 when another client holds it. A client that drives without calling
    this takes the lock on its first command anyway; calling it first lets an
    agent find out it must wait before it starts a run.
    """
    data = request.get_json(silent=True) or {}
    try:
        client = _request_client()
    except InvalidClient:
        return _bad_client_response()
    ok, body = _control_lock.acquire(client, label=str(data.get("label") or ""),
                                     ttl_s=data.get("ttl_s"))
    if ok:
        return jsonify(body)
    return jsonify(body), (400 if body.get("code") == "client_required" else 423)


@app.route("/api/control/release", methods=["POST"])
def api_control_release():
    """Release the control lock. Body: {force?, reason?}.

    Only the holder can release it, unless force is true: that is the way for
    a person at the telescope to take over from an agent.
    """
    data = request.get_json(silent=True) or {}
    try:
        client = _request_client()
    except InvalidClient:
        return _bad_client_response()
    force = data.get("force") is True or str(data.get("force")).lower() == "true"
    ok, body = _control_lock.release(client, force=force,
                                     reason=str(data.get("reason") or ""))
    return (jsonify(body), 200) if ok else (jsonify(body), 409)


# ── Shared state ───────────────────────────────────────────────────────────────

_state: dict[str, Any] = {
    "server":    None,
    "connected": False,
    "telescope": {
        "enabled":   False,
        "connected": False,
        "error":     None,       # user-facing reason the last connect attempt failed
        "slewing":   None,
        "parked":    None,
        "tracking":  None,
        "ra":        None,
        "dec":       None,
        "busy":      False,
        # CoverCalibrator cover state int, "not supported" if the scope has no
        # cover, or None if unknown (see _state["cover"]["error"])
        "arm_state": None,
        "arm_busy":  False,
        # "cover" (ALPACA cover device), "native" (Seestar TCP 4700), or None
        "arm_control": None,
        "site_time": None,      # last mount site/UTC sync + read-back (issue #149)
        # Star shape of the last frame checked while the mount said it was
        # tracking (issue #261): trailed stars mean it is not, whatever it says.
        "trailing":  None,
        # Set when blind-solved frames move across the sky while the mount
        # reports tracking and an unchanged RA/Dec (issue #347).
        "sky_drift": None,
        # ISO-8601 UTC time of the last successful device read (issue #208);
        # /api/status adds age_s computed from it at request time.
        "updated_at": None,
    },
    "camera": {
        "enabled":          False,
        "connected":        False,
        "error":            None,
        "state":            None,
        "state_name":       None,
        "image_ready":      None,
        "blank_frame":      None,  # set when the last frame got no light (#202)
        "exposing":         False,
        "exposure_start_ts": None,
        "exposure_duration": None,
        "exposure_readout_timeout": None,
        "exposure_generation": 0,
        "last_exposure": None,  # {request_id, done, fits_written, error}
    },
    "focuser": {
        "enabled":   False,
        "supported": None,       # False: no such device; None: not probed/unknown
        "connected": False,
        "error":     None,
        "position":  None,
        "moving":    False,
        "autofocus_running": False,
    },
    "filterwheel": {
        "enabled":   False,
        "supported": None,
        "connected": False,
        "error":     None,
        "position":  None,       # 0-based slot, -1 while rotating
        "name":      None,
        "names":     [],
        # {slot: AAVSO band its frames are reported under, None = not measured}
        "reports_as": {},
        "current_reports_as": None,
    },
    "cover": {
        "enabled":   False,
        "connected": False,
        "error":     None,
    },
    "safety": {
        "safe":              True,
        "parked":            False,
        "reason":            "",
        "heartbeat_ok":      True,
        "disconnected_secs": None,
        "sun_elevation":     None,
        "dawn_threshold":    -18.0,
    },
    "image_captured": False,
    "image_id":       0,
    "error":          None,
    "pier_cam": {
        "enabled":   False,
        "streaming": False,
        "error":     None,
    },
    "image_watcher": {
        "enabled":    False,
        "watch_path": "",
        "last_file":  None,
        "last_header": {},
    },
    "photometry": {
        "enabled":     False,
        "last_result": None,   # most recent measurement dict
        "last_export": None,   # path to most recent exported FITS file
        "last_rejection": None,  # run_pipeline_ex rejection when result is None
        "running":     False,
        "queued":      0,      # FITS paths waiting in the photometry queue
        "queue":       None,   # _PhotometryQueue.summary() (priority mix, purges)
        "history":     [],     # rolling last 20 measurements this session
        "recent_results": [],  # full measurement dicts (last 10), for manual AAVSO submit (#295)
    },
    "aavso": {
        "last_submission": None,   # most recent submit() result dict
        "recent_submissions": {},  # {target_name: bjd} — dedup gate
    },
}
_state_lock = threading.Lock()

# Full measurement dicts kept for the manual AAVSO submit path (issue #295).
_RECENT_RESULTS_MAX = 10
# Serialises the duplicate check, WebObs POST and acceptance record so the
# automatic worker and a manual submit can never both post the same point.
_aavso_submit_lock = threading.RLock()

# Bounded queue for photometry jobs.  A single worker thread drains this queue
# so rapid captures don't race each other and multi-frame sequences don't lose
# measurements while the previous plate-solve is still running.
_PHOT_QUEUE_MAX = 50

# Starfront 2026-09-26 (NodeAgent 1.0.92): the queue sat at ~49 stale jobs from
# earlier nights, so tonight's SS Cyg science coadds waited behind the backlog
# (or were dropped at the cap) and never produced a magnitude, while the
# backlog's ASTAP solves contended with live-stack centering (Error 1279).
# Jobs now carry a priority and an enqueue time: science frames NodeAgent
# captured tonight go first, stale jobs are purged, and a full queue evicts
# the oldest lowest-priority backlog job instead of dropping fresh science.
_PHOT_PRIO_PINNED = -1   # operator-prioritized via API / MCP
_PHOT_PRIO_SCIENCE = 0   # science coadd / named-target frames NodeAgent captured
_PHOT_PRIO_CAPTURE = 1   # other NodeAgent frames (fits_export/, data/fits/)
_PHOT_PRIO_WATCHER = 2   # watcher-discovered frames (MyWorks subs, backlog)
_PHOT_PRIO_LABELS = {
    _PHOT_PRIO_PINNED: "pinned",
    _PHOT_PRIO_SCIENCE: "science",
    _PHOT_PRIO_CAPTURE: "capture",
    _PHOT_PRIO_WATCHER: "watcher",
}
# A queued job older than this (or a FITS last written longer ago) belongs to
# an earlier night and is purged. photometry.queue_max_age_hours; 0 disables.
_PHOT_QUEUE_MAX_AGE_H_DEFAULT = 12.0
# A FITS mtime further back than this is not trusted as "written on an earlier
# night": Seestar MyWorks files carry the scope's own clock, which can reset
# to a date years off when it was not synced from the app. Such files are not
# refused on mtime alone (enqueue-time expiry still bounds them in the queue).
_PHOT_FILE_MTIME_TRUST_MAX_S = 30 * 86400.0
# How long the worker defers to a running live stack / auto-centering before
# processing one job anyway. photometry.queue_yield_to_live_max_s.
_PHOT_YIELD_TO_LIVE_MAX_S_DEFAULT = 1200.0


def _photometry_job_path(job: object) -> str:
    if isinstance(job, dict):
        return str(job.get("path") or "")
    return str(job or "")


class _PhotometryQueue:
    """Bounded priority queue of photometry jobs (FIFO within a priority).

    Drop-in for the ``queue.Queue`` subset the worker used (``put_nowait``,
    ``get``, ``qsize``, ``task_done``) plus ``purge`` / ``clear`` /
    ``summary`` / ``items`` for the status + MCP surface. Job payloads are
    unchanged (a path string, or a dict with path + target overrides).

    Callers compute anything that touches config, ``_state_lock`` or the
    filesystem *before* calling in: this class's lock is never held while
    another lock is taken, so ``_state_lock`` → queue ordering is safe.
    """

    def __init__(self, maxsize: int):
        self.maxsize = int(maxsize)
        self._cond = threading.Condition()
        self._entries: list[dict] = []
        self._seq = 0
        self._inflight_key: str | None = None
        self.purged_total = 0
        self.evicted_total = 0
        self.last_purge: dict | None = None

    def qsize(self) -> int:
        with self._cond:
            return len(self._entries)

    def put_nowait(self, job: object, *, priority: int | None = None,
                   key: str | None = None,
                   enqueued_at: float | None = None) -> dict:
        """Queue *job*; returns ``{"status": queued|merged, "evicted": [...]}``.

        A job whose *key* (realpath) is already queued is merged instead of
        duplicated — the fits_export watcher and the expose/stack path both
        enqueue the same frame. Raises ``queue.Full`` only when the queue is
        full of jobs at least as important as this one.
        """
        path = _photometry_job_path(job)
        if priority is None:
            priority = _PHOT_PRIO_WATCHER
        if key is None:
            key = path
        now = time.time() if enqueued_at is None else float(enqueued_at)
        with self._cond:
            # The watcher's plain-path duplicate of the frame being solved
            # right now adds nothing; a dict job (target identity) still queues.
            if key == self._inflight_key and not isinstance(job, dict):
                return {"status": "merged", "evicted": []}
            for entry in self._entries:
                if entry["key"] == key:
                    if priority < entry["priority"]:
                        entry["priority"] = priority
                    # Prefer the payload that carries target identity/coords.
                    if isinstance(job, dict) and not isinstance(entry["job"], dict):
                        entry["job"] = job
                    return {"status": "merged", "evicted": []}
            evicted: list[object] = []
            if len(self._entries) >= self.maxsize:
                worst = max(self._entries,
                            key=lambda e: (e["priority"], -e["seq"]))
                if worst["priority"] <= priority:
                    raise queue.Full
                self._entries.remove(worst)
                self.evicted_total += 1
                evicted.append(worst["job"])
            self._seq += 1
            self._entries.append({
                "job": job, "path": path, "key": key,
                "priority": int(priority), "enqueued_at": now,
                "seq": self._seq,
            })
            self._cond.notify()
            return {"status": "queued", "evicted": evicted}

    def get(self, block: bool = True, timeout: float | None = None) -> object:
        return self.get_entry(block=block, timeout=timeout)["job"]

    def get_entry(self, block: bool = True,
                  timeout: float | None = None) -> dict:
        with self._cond:
            if block:
                deadline = None if timeout is None else time.monotonic() + timeout
                while not self._entries:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise queue.Empty
                    self._cond.wait(remaining)
            elif not self._entries:
                raise queue.Empty
            best = min(self._entries, key=lambda e: (e["priority"], e["seq"]))
            self._entries.remove(best)
            self._inflight_key = best["key"]
            return dict(best)

    def task_done(self) -> None:  # queue.Queue compatibility; job finished
        with self._cond:
            self._inflight_key = None

    def items(self) -> list[dict]:
        with self._cond:
            ordered = sorted(self._entries, key=lambda e: (e["priority"], e["seq"]))
            return [dict(e) for e in ordered]

    def remove(self, seqs: set, reasons: dict | None = None) -> list[dict]:
        """Remove entries by seq (after an out-of-lock staleness check)."""
        with self._cond:
            gone = [e for e in self._entries if e["seq"] in seqs]
            self._entries = [e for e in self._entries if e["seq"] not in seqs]
            if gone:
                self.purged_total += len(gone)
                counts: dict[str, int] = {}
                for e in gone:
                    r = (reasons or {}).get(e["seq"], "cleared")
                    counts[r] = counts.get(r, 0) + 1
                self.last_purge = {"at": time.time(), "removed": len(gone),
                                   "reasons": counts}
            return gone

    def prioritize(self, seqs: set) -> list[dict]:
        """Pin entries (by seq) ahead of everything, keeping their order."""
        with self._cond:
            hit = [e for e in self._entries if e["seq"] in seqs]
            for e in hit:
                e["priority"] = _PHOT_PRIO_PINNED
            return [dict(e) for e in hit]

    def clear(self) -> list[dict]:
        with self._cond:
            seqs = {e["seq"] for e in self._entries}
        return self.remove(seqs)

    def summary(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._cond:
            by_prio = {label: 0 for label in _PHOT_PRIO_LABELS.values()}
            oldest = None
            for e in self._entries:
                label = _PHOT_PRIO_LABELS.get(e["priority"], str(e["priority"]))
                by_prio[label] = by_prio.get(label, 0) + 1
                if oldest is None or e["enqueued_at"] < oldest:
                    oldest = e["enqueued_at"]
            return {
                "size": len(self._entries),
                "max": self.maxsize,
                "by_priority": by_prio,
                "oldest_age_s": round(now - oldest, 1) if oldest is not None else None,
                "purged_total": self.purged_total,
                "evicted_total": self.evicted_total,
                "last_purge": dict(self.last_purge) if self.last_purge else None,
            }


_phot_queue: _PhotometryQueue = _PhotometryQueue(maxsize=_PHOT_QUEUE_MAX)

# ── SNR-collapse tracking (issue #96) ───────────────────────────────────────
# Per-target memory of the last quality=poor attempt, so a second poor result
# can be classified against the first (SNR got worse despite a longer
# exposure ⇒ collapse, not "needed more time"). Cleared as soon as a target
# stops coming back poor (a real pass, or a non-poor rejection upstream).
_poor_quality_lock = threading.Lock()
_poor_quality_last: dict[str, dict] = {}     # target -> {"snr":, "exp_dur":}
_poor_quality_retries: dict[str, int] = {}   # target -> auto-recenter attempts used
_SNR_COLLAPSE_MAX_RETRIES = 1                # one automatic recenter+retry per streak

# ── Issue #116: uncommanded slew / empty-field / preview-during-capture ─────
# Tolerance for "still on the commanded target" checks. ~1° catches Vega
# (~RA 279°, Dec +38.8) and the Cygnus-ish Starfront pointing
# (RA 20.22h / Dec +38.4) vs T CrB (RA 15.99h / Dec +25.9) without
# false-alarming on normal Seestar settle error.
_POINTING_TOLERANCE_DEG = 1.0


def _science_capture_active() -> bool:
    """True while a science expose owns the camera (manual or schedule).

    NodeAgent does **not** issue Seestar firmware ``SET_PREVIEW_PAGE`` /
    IA / bright-star calibration itself (that command comes from the Seestar
    iOS/Mac app or onboard firmware — confirmed on the 2026-09-13 T CrB
    night when the app was concurrently commanding the mount). What we *can*
    do is refuse our own preview-like camera work (live stacking, centering
    exposures, autofocus frames) while a science expose is active, so we do
    not compound a capture-is-active race.
    """
    with _state_lock:
        if _state["camera"].get("exposing"):
            return True
    with _sched_lock:
        if (_sched_state.get("running")
                and _sched_state.get("current_phase") == "exposing"):
            return True
    with _imaging_lock:
        # The unattended imaging handoff (_run_imaging_block) slews, centres
        # and stacks for hours after _sched_state["running"] has already
        # gone False (the schedule is marked done before imaging starts) --
        # without this, none of the mid-expose hijack guards built for
        # issues #116/#120/#123/#131/#135 (slew refusal, park guard, expose
        # guard) protect the mount during it.
        if _imaging_state.get("running"):
            return True
    return False


def _preview_commands_allowed() -> bool:
    """False when SET_PREVIEW_PAGE-like / preview / IA work must be gated."""
    return not _science_capture_active()


def _manual_expose_owns_camera() -> bool:
    """True when ``/api/camera/expose`` (MCP ``node_expose``) holds the latch.

    Schedule frames do **not** set ``camera.exposing`` — they use
    ``_sched_state["current_phase"] == "exposing"``. So this is specifically
    the manual/MCP science path that schedule / auto-recenter / nudge must
    not hijack mid-expose (Starfront 2026-09-20/21 Dec +61° re-slew).
    """
    with _state_lock:
        return bool(_state["camera"].get("exposing"))


def _clear_latch_before_recovery_slew(*, label: str = "") -> None:
    """Soft-abort firmware capture-active before a recovery goto.

    Starfront: mid-expose abort → immediate ``begin_slew`` without clearing
    the Seestar capture latch yields Error 1279 / motion aborts on the next
    StartExposure. Mirror post-expose ``clear_capture_latch`` here.
    """
    if _cam is None or not hasattr(_cam, "clear_capture_latch"):
        return
    try:
        _cam.clear_capture_latch(settle_s=5.0)
    except Exception as exc:
        logger.warning(
            "clear_capture_latch before recovery slew%s failed: %s",
            f" [{label}]" if label else "",
            exc,
        )


def _pointing_off_target(
    actual_ra_h: float,
    actual_dec_deg: float,
    commanded_ra_h: float,
    commanded_dec_deg: float,
    tol_deg: float = _POINTING_TOLERANCE_DEG,
) -> bool:
    """True when ALPACA pointing is farther than *tol_deg* from commanded.

    Inputs are ALPACA convention: RA in hours, Dec in degrees. Pure — safe
    to unit-test with the T CrB vs Vega / Cygnus Starfront numbers.
    """
    from alpaca.platesolve import angular_separation_arcmin
    sep_arcmin = angular_separation_arcmin(
        float(actual_ra_h) * 15.0, float(actual_dec_deg),
        float(commanded_ra_h) * 15.0, float(commanded_dec_deg),
    )
    return sep_arcmin > (float(tol_deg) * 60.0)


def _read_mount_radec() -> tuple:
    """Best-effort (ra_h, dec_deg) from the live telescope, or (None, None)."""
    if _tel is None:
        return None, None
    try:
        return float(_tel.ra()), float(_tel.dec())
    except Exception as exc:
        logger.warning("Could not read mount RA/Dec: %s", exc)
        return None, None


def _mount_left_target(commanded_ra_h: float, commanded_dec_deg: float,
                       tol_deg: float = _POINTING_TOLERANCE_DEG) -> bool:
    """True if the mount is slewing or pointed far from the commanded target."""
    if _tel is None:
        return False
    try:
        if _tel.is_slewing():
            return True
    except Exception:
        pass
    ra_h, dec = _read_mount_radec()
    if ra_h is None or dec is None:
        return False
    return _pointing_off_target(ra_h, dec, commanded_ra_h, commanded_dec_deg, tol_deg)


def _verify_pointing(
    commanded_ra_h: float,
    commanded_dec_deg: float,
    *,
    label: str = "",
    tol_deg: float = _POINTING_TOLERANCE_DEG,
) -> bool:
    """Log and return True when the mount is still on the commanded target."""
    ra_h, dec = _read_mount_radec()
    if ra_h is None or dec is None:
        return True  # cannot verify — do not fail open into a false abort
    if _pointing_off_target(ra_h, dec, commanded_ra_h, commanded_dec_deg, tol_deg):
        from alpaca.platesolve import angular_separation_arcmin
        sep = angular_separation_arcmin(
            ra_h * 15.0, dec, commanded_ra_h * 15.0, commanded_dec_deg,
        )
        logger.error(
            "Pointing off-target%s: mount RA=%.4fh Dec=%+.4f° vs commanded "
            "RA=%.4fh Dec=%+.4f° (Δ=%.2f′ > %.0f°) — aborting rather than "
            "photometrying a wrong/empty field (issues #116/#120)",
            f" [{label}]" if label else "",
            ra_h, dec, commanded_ra_h, commanded_dec_deg, sep, tol_deg,
        )
        return False
    try:
        if _tel is not None and _tel.is_slewing():
            logger.error(
                "Mount is slewing%s while on a science target — treating as "
                "off-target (issue #116)",
                f" [{label}]" if label else "",
            )
            return False
    except Exception:
        pass
    return True





def _post_readout_slew_poisons_fits(on_target_at_image_ready: bool) -> bool:
    """Issue #120: a park/slew *after* ImageReady must not discard an on-target FITS.

    Seestar firmware can goto a Cygnus-ish park after readout even with the
    phone app quit. If ALPACA was on the commanded target when ImageReady
    fired, the science frame is good — keep it and run photometry on the
    ``fits_export`` path. Mid-expose / at-ImageReady off-target still poisons.
    """
    return not bool(on_target_at_image_ready)


def _fits_export_night_utc(ts: float | None = None) -> str:
    """UTC calendar date used for fits_export/YYYY-MM-DD/ (same as expose writers)."""
    return time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else time.time()))


def _fits_path_night_utc(fits_path: str) -> str | None:
    """Return YYYY-MM-DD from a fits_export/<date>/... path, else None."""
    try:
        parts = pathlib.Path(os.path.normpath(fits_path)).parts
        for i, part in enumerate(parts):
            if part == "fits_export" and i + 1 < len(parts):
                night = parts[i + 1]
                if (len(night) == 10 and night[4] == "-" and night[7] == "-"
                        and night[:4].isdigit() and night[5:7].isdigit()
                        and night[8:10].isdigit()):
                    return night
        # Fallback: parent dir is YYYY-MM-DD (common for fits_export listings).
        parent = pathlib.Path(fits_path).parent.name
        if (len(parent) == 10 and parent[4] == "-" and parent[7] == "-"
                and parent[:4].isdigit() and parent[5:7].isdigit()
                and parent[8:10].isdigit()):
            return parent
    except Exception:
        return None
    return None


def _is_previous_night_fits(fits_path: str, *, tonight: str | None = None) -> bool:
    """True when *fits_path* lives under an older fits_export/YYYY-MM-DD night.

    Issue #123: operators must not enqueue yesterday's FITS as tonight's data.
    """
    night = _fits_path_night_utc(fits_path)
    if not night:
        return False
    today = tonight or _fits_export_night_utc()
    return night < today


def _camera_unreachable_exc(exc: BaseException) -> bool:
    """True when an ALPACA call failed because the camera dropped off the LAN."""
    text = f"{type(exc).__name__}: {exc}".lower()
    needles = (
        "timed out", "timeout", "refused", "no route to host",
        "network is unreachable", "connectionerror", "connection aborted",
        "failed to establish a new connection", "remotodisconnected",
        "can't reach", "cannot connect", "name or service not known",
        "broken pipe", "connection reset",
    )
    return any(n in text for n in needles)


def _remember_commanded_slew(ra_h: float, dec_deg: float, *, label: str = "",
                             sky_ra_h: Optional[float] = None,
                             sky_dec_deg: Optional[float] = None,
                             verified: bool = True) -> None:
    """Persist the last operator/schedule commanded RA/Dec for mid-expose gates.

    ``ra``/``dec`` are mount coordinates (what the guard compares with).
    ``sky_ra``/``sky_dec`` are the celestial target when it differs, e.g.
    after an offset-corrected centering; FITS headers and photometry use it.
    ``verified=False`` marks a centering goto the plate solver has not yet
    confirmed: the guard still uses it, but a coadd gets no coordinates from
    it until _confirm_centered_record() runs.
    """
    entry = {
        "ra": float(ra_h),
        "dec": float(dec_deg),
        "label": str(label or ""),
        "ts": time.time(),
    }
    if sky_ra_h is not None and sky_dec_deg is not None:
        entry["sky_ra"] = float(sky_ra_h)
        entry["sky_dec"] = float(sky_dec_deg)
    if not verified:
        entry["unverified"] = True
    with _state_lock:
        _state["last_commanded_slew"] = entry


def _confirm_centered_record() -> None:
    """A centering run succeeded: its last goto's sky target is now trusted."""
    with _state_lock:
        last = _state.get("last_commanded_slew")
        if last and last.get("label") == "center":
            last.pop("unverified", None)


# A commanded slew older than this is not useful for tonight's expose or coadd.
_COMMANDED_SLEW_MAX_AGE_S = 6 * 3600


def _commanded_sky_radec() -> tuple:
    """Celestial (ra_h, dec_deg) of the last commanded pointing, or (None, None)."""
    with _state_lock:
        last = _state.get("last_commanded_slew") or {}
        ra = last.get("sky_ra", last.get("ra"))
        dec = last.get("sky_dec", last.get("dec"))
        ts = last.get("ts") or 0.0
        unverified = bool(last.get("unverified"))
    if ra is None or dec is None or unverified:
        return None, None
    if time.time() - float(ts) > _COMMANDED_SLEW_MAX_AGE_S:
        return None, None
    return float(ra), float(dec)



# An accepted goto with no RA/Dec of its own (Alt-Az) leaves a "pending"
# record. The driver can report Slewing a moment after it accepts a goto, so
# a "not slewing" reading counts only after this long and once the position
# has stopped changing between reads.
_PENDING_GOTO_SETTLE_S = 5.0
_STILL_CHECK_INTERVAL_S = 1.0
_STILL_TOLERANCE_DEG = 0.02


def _mark_pending_goto(label: str) -> None:
    """Record that a goto with no RA/Dec record was accepted. Call it under
    _device_lock in the same block that issues the goto."""
    with _state_lock:
        _state["last_commanded_slew"] = {
            "pending": True, "label": str(label or ""), "ts": time.time()}


def _pending_goto_age_s() -> Optional[float]:
    """Seconds since the pending goto was accepted, or None if there is none."""
    with _state_lock:
        last = _state.get("last_commanded_slew") or {}
        if not last.get("pending"):
            return None
        age = time.time() - float(last.get("ts") or 0.0)
    return None if age > _COMMANDED_SLEW_MAX_AGE_S else age


def _pending_goto_token() -> Optional[float]:
    """Identity of the pending goto (its accept time), or None."""
    with _state_lock:
        last = _state.get("last_commanded_slew") or {}
        return float(last.get("ts") or 0.0) if last.get("pending") else None


def _same_position(a: tuple, b: tuple) -> bool:
    if None in a or None in b:
        return False
    dra = abs(a[0] - b[0]) * 15.0
    dra = min(dra, 360.0 - dra) * math.cos(math.radians(a[1]))
    return math.hypot(dra, a[1] - b[1]) <= _STILL_TOLERANCE_DEG


def _mount_moving_now(prev_pos: Optional[tuple], *, use_flag: bool) -> tuple:
    """(moving, position) for one stillness check.

    With a pending goto, "not slewing" counts only once the settle time has
    passed and the position matches the previous read. Without one, the
    status flag set by _mark_slew_started counts while ``use_flag`` is set,
    covering the moment before the driver reports Slewing.
    """
    if _tel is None:
        return False, None
    try:
        if _tel.is_slewing():
            return True, None
    except Exception:
        pass
    age = _pending_goto_age_s()
    if age is None:
        if not use_flag:
            return False, None
        with _state_lock:
            return bool(_state["telescope"].get("slewing")), None
    if age < _PENDING_GOTO_SETTLE_S:
        return True, None
    pos = _read_mount_radec()
    if prev_pos is None or not _same_position(prev_pos, pos):
        return True, pos
    return False, pos


def _wait_mount_still(timeout_s: float = 180.0,
                      cancel_check=None) -> tuple:
    """Wait until the mount is not slewing.

    Returns (still, token): still is False on timeout or cancel; token is
    the pending goto (see _pending_goto_token) the mount was found still
    under, so a caller can tell whether a newer goto was accepted since.

    A goto with no RA/Dec record (Alt-Az) leaves a pending record, so an
    expose started during it would otherwise guard whatever position the
    mount had reached. The status flag counts for the first few seconds of a
    wait with no pending goto, before the driver itself reports Slewing.
    """
    start = time.monotonic()
    prev_pos: Optional[tuple] = None
    prev_token = _pending_goto_token()
    while True:
        token = _pending_goto_token()
        if token != prev_token:
            prev_pos = None  # a new goto: its position reads start over
            prev_token = token
        moving, prev_pos = _mount_moving_now(
            prev_pos, use_flag=time.monotonic() - start < 3.0)
        if not moving and _pending_goto_token() == token:
            return True, token
        if cancel_check is not None and cancel_check():
            return False, None
        if time.monotonic() - start > timeout_s:
            return False, None
        time.sleep(_STILL_CHECK_INTERVAL_S if _pending_goto_age_s() is not None else 0.5)


def _capture_live_guard(timeout_s: float = 180.0) -> tuple:
    """(ra_h, dec_deg, error) for a manual expose with no recorded goto.

    Waits for any goto to finish, then reads and records the live position
    under _device_lock, where no new goto can start. A goto accepted between
    the wait and the lock (whatever its age by then, since its driver call
    may have held the lock past the settle time) sends it back to waiting; a
    goto that recorded its own target meanwhile is used as is.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        left = deadline - time.monotonic()
        still, token = (False, None) if left <= 0 else _wait_mount_still(
            timeout_s=left, cancel_check=_expose_cancel.is_set)
        if not still:
            if _expose_cancel.is_set():
                return None, None, None
            return None, None, "Mount still slewing — expose once it stops"
        with _device_lock:
            ra, dec = _commanded_slew_radec()
            if ra is not None and dec is not None:
                return ra, dec, None
            if _pending_goto_token() != token:
                continue  # a new goto was accepted after the wait returned
            ra, dec = _read_mount_radec()
            if ra is not None and dec is not None:
                _remember_commanded_slew(ra, dec, label="api_expose")
            return ra, dec, None


def _forget_commanded_slew() -> None:
    """Drop the recorded goto; the next expose guards the live position."""
    with _state_lock:
        _state["last_commanded_slew"] = None


def _commanded_slew_radec() -> tuple:
    """Best (ra_h, dec_deg) for mid-expose park detection, or (None, None)."""
    with _state_lock:
        last = _state.get("last_commanded_slew") or {}
        ra = last.get("ra")
        dec = last.get("dec")
        ts = last.get("ts") or 0.0
    if ra is None or dec is None:
        return None, None
    # Stale commanded slew (>6 h) is not useful for tonight's expose.
    if time.time() - float(ts) > _COMMANDED_SLEW_MAX_AGE_S:
        return None, None
    return float(ra), float(dec)


# Pauses before each mid-expose reconnect attempt: a Wi-Fi blip often outlasts
# an immediate retry.
_CAMERA_RECONNECT_DELAYS_S = (0.0, 10.0, 30.0)


def _reconnect_camera_after_drop(*, reason: str = "",
                                 cancel_check: Optional[Callable[[], bool]] = None,
                                 ) -> bool:
    """Best-effort reconnect when the camera drops mid-expose (issue #123).

    Reuses the currently configured ALPACA host/port from dashboard state /
    config. Returns True when a live Camera is available again.

    ``cancel_check`` is the caller's own cancellation signal: the schedule
    passes its schedule flag, a manual expose passes its abort event. Using
    the schedule flag for manual captures skipped recovery after any
    cancelled schedule left that flag set.
    """
    if cancel_check is None:
        cancel_check = _sched_cancelled
    global _cam
    host = port = None
    with _state_lock:
        srv = _state.get("server") or {}
        host = srv.get("address")
        port = srv.get("port")
    if not host or not port:
        cfg = _load_config()
        default = (cfg.get("alpaca") or {}).get("default_server") or {}
        host = host or default.get("address")
        port = port or default.get("port")
    if not host or not port:
        logger.error(
            "Camera reconnect skipped — no ALPACA host/port (%s)", reason or "drop")
        return False
    logger.warning(
        "Camera unreachable mid-expose — reconnecting to %s:%s (%s) (issue #123)",
        host, port, reason or "drop",
    )
    for delay in _CAMERA_RECONNECT_DELAYS_S:
        if delay:
            time.sleep(delay)
        if _manual_disconnect or cancel_check():
            return False
        try:
            body, status = _do_connect(str(host), int(port), set_as_default=False)
        except Exception as exc:
            logger.error("Camera reconnect raised: %s", exc)
            continue
        if status < 400 and _cam is not None:
            logger.info("Camera reconnected after drop (%s)", reason or "ok")
            return True
        logger.error("Camera reconnect failed: %s", body)
    return False


def _normalize_target_override(*candidates) -> str:
    """First non-empty target name / AUID from caller-supplied candidates."""
    for raw in candidates:
        val = str(raw or "").strip()
        if val:
            return val
    return ""


def _looks_like_auid(value: str) -> bool:
    """True for AAVSO AUID forms like 000-BCP-220."""
    import re
    return bool(re.fullmatch(r"\d{3}-[A-Za-z0-9]{2,4}-\d{3}", str(value or "").strip()))


def _fits_evidence_source(path: str) -> str:
    """Classify *path* as the watch path that produced it (issue #88).

    Commissioning's ``science_frame`` evidence needs to know whether the
    first genuine science FITS came in through the primary MyWorks/Seestar
    watch path or through ``fits_export`` (manual frames, MCP enqueue,
    scheduled/manual exposures that write there directly) so
    ``/api/commissioning`` can report which path actually worked.
    """
    try:
        abs_path = os.path.realpath(path)
    except Exception:
        return "unknown"
    try:
        export_abs = os.path.realpath(_fits_export_dir())
        if abs_path == export_abs or abs_path.startswith(export_abs + os.sep):
            return "fits_export"
    except Exception:
        pass
    try:
        with _state_lock:
            iw_path = str(_state.get("image_watcher", {}).get("watch_path") or "")
        if iw_path:
            iw_abs = os.path.realpath(iw_path)
            if abs_path == iw_abs or abs_path.startswith(iw_abs + os.sep):
                return "myworks"
    except Exception:
        pass
    return "manual"


def _notify_commissioning_fits(path: str) -> None:
    """Report a genuine science FITS to commissioning, whichever path found it.

    Safe to call more than once for the same file — ``observe_fits`` dedups
    on the file's sha256, so a frame observed via both the watcher that
    ingested it and the enqueue path it flows through is only counted once
    (issue #88).
    """
    if _commissioning is None:
        return
    threading.Thread(
        target=_commissioning.observe_fits,
        args=(path,),
        kwargs={"source": _fits_evidence_source(path)},
        daemon=True, name="commissioning-fits",
    ).start()


def _phot_queue_max_age_s(cfg: dict | None = None) -> float:
    cfg = cfg if cfg is not None else _load_config()
    try:
        hours = float((cfg.get("photometry") or {}).get(
            "queue_max_age_hours", _PHOT_QUEUE_MAX_AGE_H_DEFAULT))
    except (TypeError, ValueError):
        hours = _PHOT_QUEUE_MAX_AGE_H_DEFAULT
    return max(0.0, hours) * 3600.0


def _photometry_job_priority(job: object) -> int:
    """Science coadds / named-target captures first, watcher backlog last."""
    path = _photometry_job_path(job)
    if "_coadd" in os.path.basename(path).lower():
        return _PHOT_PRIO_SCIENCE
    if isinstance(job, dict) and (
            job.get("target_name") or job.get("auid")
            or job.get("ra_deg") is not None):
        return _PHOT_PRIO_SCIENCE
    try:
        norm = os.path.normpath(os.path.abspath(path))
        data_fits = os.path.normpath(os.path.abspath(os.path.join("data", "fits")))
        if norm.startswith(data_fits + os.sep):
            return _PHOT_PRIO_CAPTURE
    except Exception:
        pass
    if _fits_evidence_source(path) == "fits_export":
        return _PHOT_PRIO_CAPTURE
    return _PHOT_PRIO_WATCHER


def _photometry_job_stale_reason(path: str, *, enqueued_at: float | None = None,
                                 now: float | None = None,
                                 max_age_s: float | None = None) -> str | None:
    """Why a queued job should be dropped instead of solved, or None to keep.

    ``expired`` (queued longer than max age), ``missing`` (FITS gone) or
    ``old_file`` (FITS last written longer than max age ago — MyWorks frames
    from an earlier night have no dated directory). A transient stat error
    (SMB hiccup) keeps the job.

    ``previous_night`` (fits_export/<older date>, issue #123) applies only
    when there is no enqueue time: a job accepted before 00:00 UTC must not
    be purged seconds later just because its dated directory rolled over
    (Codex P1 on #145) — enqueue already refuses previous-night paths.
    """
    if not path:
        return "no_path"
    if enqueued_at is None and _is_previous_night_fits(path):
        return "previous_night"
    now = time.time() if now is None else now
    max_age_s = _phot_queue_max_age_s() if max_age_s is None else max_age_s
    if max_age_s > 0 and enqueued_at is not None and now - enqueued_at > max_age_s:
        return "expired"
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None
    if max_age_s > 0 and max_age_s < now - st.st_mtime <= _PHOT_FILE_MTIME_TRUST_MAX_S:
        return "old_file"
    return None


def _sync_phot_queue_state() -> None:
    """Mirror queue depth (+ summary) into _state for /api/status + MCP."""
    try:
        size = _phot_queue.qsize()
    except Exception:
        return
    summary = None
    if hasattr(_phot_queue, "summary"):
        try:
            summary = _phot_queue.summary()
            summary["dead_lettered"] = len(_photometry_dead_letter_list())
        except Exception:
            summary = None
    with _state_lock:
        _state["photometry"]["queued"] = size
        if summary is not None:
            _state["photometry"]["queue"] = summary


def _purge_stale_photometry_jobs(context: str = "enqueue") -> list[dict]:
    """Drop stale jobs (earlier night, expired, FITS gone). Returns removed entries."""
    if not hasattr(_phot_queue, "items") or not hasattr(_phot_queue, "remove"):
        return []
    entries = _phot_queue.items()
    if not entries:
        return []
    now = time.time()
    max_age_s = _phot_queue_max_age_s()
    reasons: dict = {}
    for e in entries:
        reason = ("dead_letter" if _photometry_dead_lettered(e.get("key") or "")
                  else _photometry_job_stale_reason(
                      e.get("path") or "", enqueued_at=e.get("enqueued_at"),
                      now=now, max_age_s=max_age_s,
                  ))
        if reason:
            reasons[e["seq"]] = reason
    if not reasons:
        return []
    gone = _phot_queue.remove(set(reasons), reasons)
    if gone:
        counts: dict[str, int] = {}
        for e in gone:
            r = reasons.get(e["seq"], "cleared")
            counts[r] = counts.get(r, 0) + 1
        logger.warning(
            "Photometry queue: purged %d stale job(s) on %s %s",
            len(gone), context, counts,
        )
        _telemetry.event("photometry_queue_purged", severity="info",
                         detail={"removed": len(gone), "context": context,
                                 "reasons": counts})
        _sync_phot_queue_state()
    return gone


# ── Dead letter (Starfront 2026-09-26) ──────────────────────────────────────
# Old HD 209458 b frames failed every attempt (VSP HTTP 400, same-file export
# no-op) yet kept coming back and holding queue slots. A frame that has failed
# _PHOT_MAX_ATTEMPTS times is refused (and purged from the queue) until the
# dead letter ages out after queue_max_age_hours or an operator clears it
# (POST /api/photometry/queue/clear, MCP). No filesystem access here: the key
# is only compared, never opened.
_PHOT_MAX_ATTEMPTS = 2
_PHOT_DEAD_LETTER_MAX = 200
_phot_failures_lock = threading.Lock()
_phot_failures: dict[str, dict] = {}   # realpath -> {count, reason, file, at}


def _phot_key(fits_path: str) -> str:
    try:
        return os.path.realpath(fits_path)
    except Exception:
        return str(fits_path)


def _record_photometry_outcome(fits_path: str, ok: bool, reason: str | None) -> None:
    key = _phot_key(fits_path)
    with _phot_failures_lock:
        if ok:
            _phot_failures.pop(key, None)
            return
        rec = _phot_failures.get(key)
        if rec is None:
            rec = {"count": 0, "file": os.path.basename(key)}
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["reason"] = reason
        rec["at"] = time.time()
        _phot_failures[key] = rec
        if len(_phot_failures) > _PHOT_DEAD_LETTER_MAX:
            oldest = sorted(_phot_failures.items(), key=lambda kv: kv[1].get("at", 0))
            for k, _ in oldest[:len(_phot_failures) - _PHOT_DEAD_LETTER_MAX]:
                _phot_failures.pop(k, None)
        count = rec["count"]
    if count >= _PHOT_MAX_ATTEMPTS:
        logger.warning(
            "Photometry: %s failed %d times (%s) — dead-lettered; it will not "
            "be re-queued until the FITS changes or the dead letter is cleared",
            os.path.basename(key), count, reason,
        )
        _telemetry.event("photometry_dead_lettered", severity="warning",
                         detail={"file": os.path.basename(key), "attempts": count,
                                 "reason": reason})


def _photometry_dead_lettered(key: str) -> dict | None:
    max_age_s = _phot_queue_max_age_s()
    with _phot_failures_lock:
        rec = _phot_failures.get(key)
        if not rec:
            return None
        if max_age_s > 0 and time.time() - float(rec.get("at") or 0) > max_age_s:
            _phot_failures.pop(key, None)   # aged out → one more chance
            return None
        if int(rec.get("count", 0)) < _PHOT_MAX_ATTEMPTS:
            return None
        return dict(rec)


def _photometry_dead_letter_list() -> list[dict]:
    with _phot_failures_lock:
        return [
            {"file": r.get("file"), "path": k, "attempts": r.get("count"),
             "reason": r.get("reason"), "at": r.get("at")}
            for k, r in _phot_failures.items()
            if int(r.get("count", 0)) >= _PHOT_MAX_ATTEMPTS
        ]


def _clear_photometry_dead_letter(match: str = "") -> int:
    m = str(match or "").strip().lower()
    with _phot_failures_lock:
        keys = [k for k, r in _phot_failures.items()
                if not m or m in k.lower() or m in str(r.get("reason") or "").lower()]
        for k in keys:
            _phot_failures.pop(k, None)
    return len(keys)


#: Mount tracking flag as sampled when a frame was handed to photometry (issue
#: #261, Codex P2 on #318). The queue can hold a frame for minutes, so the
#: trailing diagnosis must use this snapshot, not the mount's state when the
#: backlog finally reaches the frame. Keyed by realpath; oldest evicted first.
_FRAME_TRACKING_MAX = 512
_frame_tracking_at_capture: "collections.OrderedDict[str, Optional[bool]]" = (
    collections.OrderedDict())
_frame_tracking_lock = threading.Lock()

#: Mount state as each frame was queued, for the sky-drift check (issue #347).
#: Same keys, size and lock as ``_frame_tracking_at_capture``.
_frame_mount_at_capture: "collections.OrderedDict[str, dict]" = (
    collections.OrderedDict())


def _frame_tracking_key(fits_path: str) -> str:
    try:
        return os.path.realpath(fits_path)
    except Exception:
        return str(fits_path)


def _record_frame_tracking(fits_path: str) -> None:
    """Remember whether the mount was tracking as this frame arrived.

    The first sample wins: a re-enqueue (retry, merge) of the same file must
    not replace the state at capture with a later one. Never raises.
    """
    try:
        with _state_lock:
            tel = _state["telescope"]
            tracking = tel.get("tracking")
            mount = {"tracking": tracking, "slewing": tel.get("slewing"),
                     "ra": tel.get("ra"), "dec": tel.get("dec"),
                     "slew_gen": _slew_gen, "queued_at": time.time()}
        key = _frame_tracking_key(fits_path)
        with _frame_tracking_lock:
            if key in _frame_tracking_at_capture:
                return
            _frame_mount_at_capture[key] = mount
            while len(_frame_mount_at_capture) > _FRAME_TRACKING_MAX:
                _frame_mount_at_capture.popitem(last=False)
            _frame_tracking_at_capture[key] = (
                None if tracking is None else bool(tracking))
            while len(_frame_tracking_at_capture) > _FRAME_TRACKING_MAX:
                _frame_tracking_at_capture.popitem(last=False)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block photometry
        logger.debug("Frame tracking snapshot skipped for %s: %s", fits_path, exc)


def _enqueue_photometry(fits_path: str, target_name: str | None = None,
                        auid: str | None = None,
                        ra_deg: float | None = None,
                        dec_deg: float | None = None) -> str:
    """Submit a FITS file for photometry.

    ``target_name`` / ``auid`` (optional) override FITS OBJECT for VSP / AAVSO
    identity when the header still says ``Manual RA …`` (issues #89 / #79).

    ``ra_deg`` / ``dec_deg`` (optional) are the *commanded* target coordinates.
    Passing them matters when the mount has drifted (issue #116): FITS RA/DEC
    written from the live ALPACA pointing would be wrong, and recenter needs
    the named target's real position — not Vega / Cygnus.

    Every caller of this function — the primary watcher, the fits_export
    watcher, manual/scheduled exposures, and the MCP/API enqueue endpoint —
    is a legitimate source of a new science frame, so this is also where
    commissioning evidence is recorded (issue #88).

    Issue #123: refuse previous-night fits_export/YYYY-MM-DD paths so a stale
    frame cannot be treated as tonight's science / AAVSO submission.

    Starfront 2026-09-26: purge stale queued jobs first, then queue by
    priority (science coadds / named captures ahead of watcher backlog; a
    full queue evicts backlog rather than dropping science). Watcher-fed
    frames written on an earlier night are refused by
    ``_enqueue_watcher_photometry`` before they get here.

    Returns ``queued`` / ``merged`` on success, or ``refused_previous_night``
    / ``refused_dead_letter`` / ``dropped_full``.
    """
    if _is_previous_night_fits(fits_path):
        logger.error(
            "Photometry enqueue refused for previous-night FITS %s (issue #123)",
            fits_path,
        )
        _telemetry.event(
            "photometry_enqueue_refused_previous_night",
            severity="warning",
            detail={"path": os.path.basename(fits_path),
                    "night": _fits_path_night_utc(fits_path),
                    "tonight": _fits_export_night_utc()},
        )
        return "refused_previous_night"
    dead = _photometry_dead_lettered(_phot_key(fits_path))
    if dead is not None:
        logger.info(
            "Photometry enqueue refused for dead-lettered %s (%d failed "
            "attempts: %s)", os.path.basename(fits_path),
            int(dead.get("count", 0)), dead.get("reason"),
        )
        return "refused_dead_letter"
    _record_frame_tracking(fits_path)
    _notify_commissioning_fits(fits_path)
    override = _normalize_target_override(target_name)
    override_auid = _normalize_target_override(auid)
    job: object
    if override or override_auid or ra_deg is not None or dec_deg is not None:
        job = {"path": fits_path}
        if override:
            job["target_name"] = override
        if override_auid:
            job["auid"] = override_auid
        if ra_deg is not None:
            job["ra_deg"] = float(ra_deg)
        if dec_deg is not None:
            job["dec_deg"] = float(dec_deg)
    else:
        job = fits_path
    _purge_stale_photometry_jobs("enqueue")
    status = "queued"
    try:
        if isinstance(_phot_queue, _PhotometryQueue):
            try:
                key = os.path.realpath(fits_path)
            except Exception:
                key = fits_path
            res = _phot_queue.put_nowait(
                job, priority=_photometry_job_priority(job), key=key)
            status = str(res.get("status") or "queued")
            for dropped in res.get("evicted") or []:
                logger.warning(
                    "Photometry queue full — evicted backlog job %s for %s",
                    os.path.basename(_photometry_job_path(dropped)),
                    os.path.basename(fits_path),
                )
                _telemetry.event(
                    "photometry_queue_evicted", severity="warning",
                    detail={"evicted": os.path.basename(_photometry_job_path(dropped)),
                            "for": os.path.basename(fits_path)},
                )
        else:
            _phot_queue.put_nowait(job)
        _sync_phot_queue_state()
    except queue.Full:
        logger.warning(
            "Photometry queue full (%d items) — dropping %s",
            _PHOT_QUEUE_MAX, os.path.basename(fits_path),
        )
        _telemetry.event("photometry_queue_full", severity="warning",
                         detail={"dropped": os.path.basename(fits_path),
                                 "queue_max": _PHOT_QUEUE_MAX})
        return "dropped_full"
    return status


def _enqueue_watcher_photometry(fits_path: str) -> str:
    """Watcher entry point: refuse FITS written on an earlier night, then enqueue.

    MyWorks frames have no dated directory, so a watcher event for an old
    frame (share remount / sync) would otherwise queue an earlier night's
    work ahead of tonight's (Starfront 2026-09-26). Watcher paths come from
    the filesystem; operator/API paths are validated by their own routes.
    """
    max_age_s = _phot_queue_max_age_s()
    if max_age_s > 0:
        try:
            age_s = time.time() - os.stat(fits_path).st_mtime
        except OSError:
            age_s = None
        if age_s is not None and max_age_s < age_s <= _PHOT_FILE_MTIME_TRUST_MAX_S:
            logger.warning(
                "Photometry: skipping watcher FITS %s written %.1f h ago "
                "(> queue_max_age_hours) — earlier night's frame",
                fits_path, age_s / 3600.0,
            )
            _telemetry.event(
                "photometry_enqueue_refused_stale", severity="warning",
                detail={"path": os.path.basename(fits_path),
                        "age_h": round(age_s / 3600.0, 2)},
            )
            return "refused_stale"
    return _enqueue_photometry(fits_path)


def _live_capture_busy() -> bool:
    """True while a live stack or auto-centering run needs the CPU / ASTAP."""
    with _stack_lock:
        if _stack_state.get("running"):
            return True
    with _center_lock:
        return bool(_center_state.get("running"))


def _phot_yield_to_live_max_s() -> float:
    try:
        return max(0.0, float((_load_config().get("photometry") or {}).get(
            "queue_yield_to_live_max_s", _PHOT_YIELD_TO_LIVE_MAX_S_DEFAULT)))
    except (TypeError, ValueError):
        return _PHOT_YIELD_TO_LIVE_MAX_S_DEFAULT


_phot_yield_started: float | None = None


def _phot_worker_step(timeout: float = 1.0) -> bool:
    """One worker iteration; returns True when a job was taken off the queue.

    Defers (up to ``queue_yield_to_live_max_s``) while a live stack or
    auto-centering is running so backlog solves do not starve them, purges
    stale jobs, then runs the highest-priority job with background ASTAP
    priority (see ``src.photometry.astap_priority``).
    """
    global _phot_yield_started
    if _phot_queue.qsize() and _live_capture_busy():
        now = time.monotonic()
        if _phot_yield_started is None:
            _phot_yield_started = now
            logger.info("Photometry worker yielding to live stack / centering")
        if now - _phot_yield_started < _phot_yield_to_live_max_s():
            time.sleep(min(timeout, 1.0))
            return False
        logger.warning("Photometry worker: live capture still busy after "
                       "yield budget — processing one job")
    _phot_yield_started = None
    _purge_stale_photometry_jobs("dequeue")
    try:
        job = _phot_queue.get(block=True, timeout=timeout)
    except queue.Empty:
        return False
    _sync_phot_queue_state()
    target_name = None
    auid = None
    ra_deg = None
    dec_deg = None
    if isinstance(job, dict):
        fits_path = str(job.get("path") or "")
        target_name = _normalize_target_override(job.get("target_name"))
        auid = _normalize_target_override(job.get("auid"))
        try:
            ra_deg = float(job["ra_deg"]) if job.get("ra_deg") is not None else None
        except (TypeError, ValueError):
            ra_deg = None
        try:
            dec_deg = float(job["dec_deg"]) if job.get("dec_deg") is not None else None
        except (TypeError, ValueError):
            dec_deg = None
    else:
        fits_path = str(job)
    try:
        if fits_path:
            from src.photometry import astap_priority, ASTAP_BACKGROUND
            with astap_priority(ASTAP_BACKGROUND):
                outcome = _run_photometry_bg(
                    fits_path,
                    target_name=target_name or None,
                    auid=auid or None,
                    ra_deg=ra_deg,
                    dec_deg=dec_deg,
                )
            if isinstance(outcome, tuple) and len(outcome) == 2:
                _record_photometry_outcome(fits_path, bool(outcome[0]), outcome[1])
    finally:
        _phot_queue.task_done()
    return True


def _phot_worker() -> None:
    """Single daemon thread: process FITS files for photometry one at a time."""
    _purge_stale_photometry_jobs("startup")
    while True:
        try:
            _phot_worker_step(timeout=1.0)
        except Exception as exc:  # never let the worker thread die
            logger.error("Photometry worker iteration failed: %s", exc, exc_info=True)
            time.sleep(1.0)

# ── Schedule execution state ───────────────────────────────────────────────────

_sched_lock = threading.Lock()
_sched_state: dict = {
    "running":         False,
    "cancelled":       False,
    "current_idx":    -1,
    "current_target":  "",
    "current_phase":   "",   # waiting | slewing | exposing | done | cancelled
    "current_frame":   0,
    "total_frames":    0,
    "frames_completed": 0,   # successful science frames only (not failed writes)
    "completed":       0,
    "total":           0,
    "error":           None,
    "source":          "",   # manual | cloud | interrupt
    "items":           [],   # full observation list for the current run
}

# ── Never-idle state: the plan's contingency alternates + starvation flag ──────
# Alternates are the cloud plan's contingency ladder — pre-valued fallback
# observations the node runs locally (no cloud round-trip) to fill schedule
# gaps, failed items, and leftover dark time after the plan is exhausted.
_alternates_lock = threading.Lock()
_alternates: list[dict] = []           # validated, ordered by expected_info
_alternates_used: set[int] = set()     # indexes into _alternates already run
# Set when plan + alternates are exhausted with dark time remaining; reported
# in the heartbeat detail so cloud reflow can top this node up. Cleared on any
# new plan or interrupt.
_work_starved = threading.Event()
# Snapshot of the un-run remainder of a cloud schedule cancelled by a safety
# trip, so the unsafe→safe transition can resume it without waiting for the
# next plan poll: {"items": [...], "at": monotonic}.
_resume_lock = threading.Lock()
_resume_after_safe: Optional[dict] = None
# Slew + settle margin assumed when deciding if an alternate fits a gap.
_GAP_FILL_MARGIN_S = 120.0

# ── Image history ─────────────────────────────────────────────────────────────

_img_history: list[dict] = []          # metadata + thumbnail b64
_img_history_lock = threading.Lock()
_img_full: dict[str, str] = {}         # id → full-res b64
_img_full_lock = threading.Lock()
_img_counter = 0
_img_counter_lock = threading.Lock()

# ── Local history persistence ──────────────────────────────────────────────────
_DATA_DIR     = pathlib.Path("data")
_IMAGES_DIR   = _DATA_DIR / "images"
_HISTORY_FILE = _DATA_DIR / "camera_history.json"


def _save_history_to_disk() -> None:
    """Write image metadata + thumbnails to data/camera_history.json."""
    try:
        _DATA_DIR.mkdir(exist_ok=True)
        with _img_history_lock:
            history_copy = list(_img_history)
        atomic_write_text(_HISTORY_FILE, json.dumps(
            {"history": history_copy}, separators=(",", ":")))
    except Exception as _exc:
        logger.warning("Could not save camera history: %s", _exc)


def _save_full_image_to_disk(img_id: str, b64_full: str) -> None:
    """Write a full-resolution image as data/images/{img_id}.png."""
    try:
        _IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        with open(_IMAGES_DIR / f"{img_id}.png", "wb") as _f:
            _f.write(base64.b64decode(b64_full))
    except Exception as _exc:
        logger.warning("Could not save image %s: %s", img_id, _exc)


def _delete_image_from_disk(img_id: str) -> None:
    """Remove an evicted image file from disk (best-effort)."""
    try:
        (_IMAGES_DIR / f"{img_id}.png").unlink(missing_ok=True)
    except Exception:
        pass


def _load_history_from_disk() -> None:
    """Restore image history metadata from disk on startup."""
    global _img_counter
    if not _HISTORY_FILE.exists():
        return
    try:
        with open(_HISTORY_FILE) as _f:
            data = json.load(_f)
        entries = data.get("history", [])
        max_n = 0
        for e in entries:
            try:
                n = int(e["id"].split("_")[1])
                if n > max_n:
                    max_n = n
            except (ValueError, IndexError, KeyError):
                pass
        with _img_counter_lock:
            _img_counter = max_n
        with _img_history_lock:
            _img_history.extend(entries)
        logger.info("Restored %d images from local history", len(entries))
    except Exception as _exc:
        logger.warning("Could not load camera history: %s", _exc)


_CAMERA_STATES = {
    0: "Idle", 1: "Waiting", 2: "Exposing",
    3: "Reading", 4: "Downloading", 5: "Error",
}


# ── Log broadcasting ───────────────────────────────────────────────────────────

_subscribers: list[queue.Queue] = []
_subscribers_lock = threading.Lock()
_log_history: list[dict] = []


def _broadcast(entry: dict) -> None:
    with _subscribers_lock:
        _log_history.append(entry)
        if len(_log_history) > 300:
            del _log_history[:-300]
        dead = []
        for q in _subscribers:
            try:
                q.put_nowait(entry)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _subscribers.remove(q)


class _BroadcastHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        ))

    def emit(self, record: logging.LogRecord) -> None:
        _broadcast({
            "time":  time.strftime("%H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "name":  record.name,
            "msg":   self.format(record),
        })


logging.getLogger().addHandler(_BroadcastHandler())
logger = logging.getLogger("dashboard")


class _StdoutCapture:
    def write(self, text: str) -> None:
        text = text.strip()
        if text:
            logging.getLogger("stdout").info(text)

    def flush(self) -> None:
        pass


sys.stdout = _StdoutCapture()  # type: ignore[assignment]


# ── Device handles ─────────────────────────────────────────────────────────────

_tel:   Optional[Telescope]        = None
_cam:   Optional[Camera]           = None
_cover: Optional[CoverCalibrator]  = None
# Connected Seestar whose arm is moved with ALPACA Unpark/Park when it has no
# ALPACA cover device.
_seestar_arm: Optional[Telescope] = None
_foc:   Optional[Focuser]          = None
_wheel: Optional[FilterWheel]      = None
_last_image_b64: Optional[str] = None
_last_image_lock = threading.Lock()

# Serializes all state-changing device commands (slew/park/expose/etc.) so the
# scheduler, manual UI routes, and horizon scan can't drive the mount/camera
# concurrently.  Read-only polling (the poller loop) and abort/emergency-park
# intentionally do NOT take this lock — they must be able to interrupt.
_device_lock = threading.RLock()

# Set to request cancellation of an in-flight manual exposure.  Cleared at the
# start of each manual exposure.
_expose_cancel = threading.Event()

# How much extra wall-clock time beyond the exposure's own duration + readout
# budget we allow before treating the "exposing" latch as stuck rather than
# genuinely in progress (issue #95).  Camera.expose() already fails fast with
# its own TimeoutError at duration+readout_timeout, so this is pure margin for
# that exception to propagate and the worker thread's `finally` to run before
# we conclude the latch was orphaned (e.g. by a hang in a device call that
# never raised).
_STALE_EXPOSURE_GRACE_S = 60.0


def _exposure_lock_is_stale(cam_state: dict) -> bool:
    """True if ``exposing`` has been set far longer than any real capture
    started at ``exposure_start_ts`` could plausibly still be running.

    A healthy capture is never flagged: the budget is the exposure's own
    duration plus its readout timeout plus a generous grace period, so this
    only fires once Camera.expose()'s own fail-fast timeout should already
    have fired and unwound the worker thread (issue #95).
    """
    start = cam_state.get("exposure_start_ts")
    if start is None:
        # exposing=True with no timestamp is an inconsistent state that can
        # only be left over from a previous bug — never block on it.
        return True
    duration = cam_state.get("exposure_duration") or 0.0
    readout_timeout = cam_state.get("exposure_readout_timeout") or 120.0
    budget = float(duration) + float(readout_timeout) + _STALE_EXPOSURE_GRACE_S
    return (time.time() - start) > budget

_pier_cam_frame: Optional[bytes] = None
_pier_cam_frame_lock = threading.Lock()
_pier_cam_pause = threading.Event()
_pier_cam_stop  = threading.Event()


class FitsWriteError(RuntimeError):
    """The camera readout succeeded, but its science FITS could not be saved."""


def _record_blank_frame(report: Optional[dict], fits_path: str = "",
                        filter_name: str = "") -> None:
    """Publish (or clear) the no-light flag in /api/status (issue #202)."""
    with _state_lock:
        if report:
            report = dict(
                report,
                fits_file=os.path.basename(fits_path) if fits_path else "",
                arm_state=_state["telescope"].get("arm_state"),
                filter=filter_name or None,
                at=time.time(),
            )
        _state["camera"]["blank_frame"] = report
    if report:
        logger.error("%s (median %s, p99.9 %s, %d stars)", report["message"],
                     report["median"], report["p999"], report["star_count"])
        _telemetry.event("blank_frame", severity="warning", detail=report)


def _selected_filter_name() -> str:
    """Physical filter in the beam: the running schedule item's, else the wheel's."""
    with _sched_lock:
        if _sched_state.get("running"):
            name = str(_sched_state.get("current_filter") or "")
            if name:
                return name
    with _state_lock:
        return str(_state["filterwheel"].get("name") or "")


def _capture_image(fits_path: Optional[str] = None,
                   exp_dur: Optional[float] = None,
                   target: Optional[str] = None) -> Optional[str]:
    """Download the last camera image, store it globally, and return its b64.

    If fits_path is provided, also write a FITS file with the raw (un-stretched)
    pixel data and whatever header fields the camera exposes.  This is used by
    the schedule runner so the photometry pipeline has a science-grade file to
    work with rather than a display-stretched PNG.

    ``target``, when given, is written to the OBJECT header keyword — this is
    the only signal run_pipeline() and _frame_has_target() use to identify a
    targeted exposure vs. an anonymous survey/contributor frame, so a scheduled
    observation with no OBJECT silently falls through to the survey-only path
    and never produces a measurement.
    """
    global _last_image_b64
    if _cam is None:
        return None
    try:
        import numpy as np
        from PIL import Image

        logger.info("Downloading image array from camera…")
        raw = _cam.image_array()
        arr_raw = np.array(raw, dtype=np.float32)

        # ASCOM Alpaca returns (W, H) or (3, W, H); reshape to (H, W) or (H, W, 3)
        arr_display = arr_raw.copy()
        if arr_display.ndim == 3 and arr_display.shape[0] in (1, 3):
            arr_display = np.transpose(arr_display, (1, 2, 0))
            if arr_display.shape[2] == 1:
                arr_display = arr_display[:, :, 0]

        # ── Save FITS (raw, un-stretched) ──────────────────────────────────
        if fits_path:
            try:
                from astropy.io import fits as _fits
                import time as _time

                # Seestar Alpaca returns (H, W) directly — no transposition needed
                sci = arr_raw if arr_raw.ndim == 2 else arr_raw[0]

                hdr = _fits.Header()
                hdr["SIMPLE"]   = True
                hdr["BITPIX"]   = -32
                hdr["NAXIS"]    = 2
                hdr["NAXIS1"]   = sci.shape[1]
                hdr["NAXIS2"]   = sci.shape[0]
                # Pull what we can from the camera device
                if exp_dur is None:
                    with _state_lock:
                        exp_dur = _state["camera"].get("exposure_duration")
                # DATE-OBS is the exposure *start* per the FITS convention (the
                # photometry BJD mid-point correction depends on it); we save
                # right after readout, so start ≈ now − exposure duration.
                _start = _time.time() - float(exp_dur or 0.0)
                hdr["DATE-OBS"] = _time.strftime("%Y-%m-%dT%H:%M:%S", _time.gmtime(_start))
                if exp_dur is not None:
                    hdr["EXPTIME"] = float(exp_dur)
                try:
                    hdr["CCD-TEMP"] = _cam.ccd_temperature()
                except Exception:
                    pass
                # What photometry needs to treat this sensor correctly
                from src.telescope_specs import camera_number, is_bayer_camera
                full_scale = camera_number(_cam, "maxadu")
                if full_scale:
                    hdr["SATURATE"] = full_scale
                if sci.ndim == 2 and is_bayer_camera(_cam):
                    # Marks a mosaic; the pattern itself doesn't affect luminance.
                    hdr["BAYERPAT"] = "CFA"
                # Telescope pointing
                with _state_lock:
                    ra  = _state["telescope"].get("ra")
                    dec = _state["telescope"].get("dec")
                if ra is not None and dec is not None:
                    hdr["RA"]  = round(float(ra) * 15.0, 6)   # hours→degrees
                    hdr["DEC"] = round(float(dec), 6)
                # Durable execution provenance follows the frame into the
                # photometry and cloud payloads without changing camera APIs.
                # Gate on an actively running schedule so completed runs' stale
                # current_* fields cannot overwrite a manual OBJECT label.
                with _sched_lock:
                    sched_running = bool(_sched_state.get("running"))
                    item_id = (
                        str(_sched_state.get("current_item_id") or "")
                        if sched_running else "")
                    sched_target = (
                        str(_sched_state.get("current_target") or "")
                        if sched_running else "")
                    filt = (
                        str(_sched_state.get("current_filter") or "")
                        if sched_running else "")
                object_name = (target or sched_target or "").strip()
                if object_name:
                    hdr["OBJECT"] = object_name[:68]
                filt = filt or _selected_filter_name()
                if filt:
                    hdr["FILTER"] = filt[:68]
                if item_id:
                    hdr["BSITEM"] = item_id[:68]
                if _rehearsal_active():
                    hdr[REHEARSAL_FITS_KEY] = (True, "rehearsal frame: local files only")
                hdu = _fits.PrimaryHDU(data=sci.astype(np.float32), header=hdr)
                pathlib.Path(fits_path).parent.mkdir(parents=True, exist_ok=True)
                hdu.writeto(fits_path, overwrite=True)
                logger.info("FITS saved: %s  shape=%s", fits_path, sci.shape)
            except Exception as exc:
                message = f"FITS save failed at '{fits_path}': {exc}"
                logger.error(message)
                raise FitsWriteError(message) from exc

        filter_name = _selected_filter_name()
        from src.telescope_specs import camera_number
        _record_blank_frame(
            inspect_frame(arr_raw, exposure_s=exp_dur,
                          full_scale=camera_number(_cam, "maxadu")),
            fits_path or "", filter_name)

        # ── Display PNG (stretched for viewing) ───────────────────────────
        mn, mx = float(arr_display.min()), float(arr_display.max())
        if mx > mn:
            arr_display = (arr_display - mn) / (mx - mn) * 255.0
        arr_display = arr_display.clip(0, 255).astype(np.uint8)

        mode = "RGB" if arr_display.ndim == 3 else "L"
        img = Image.fromarray(arr_display, mode=mode)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()

        with _last_image_lock:
            _last_image_b64 = b64
        with _state_lock:
            # A requested science frame only counts as captured once the FITS
            # write above has succeeded. A display PNG is not a substitute.
            _state["image_captured"] = not fits_path or pathlib.Path(fits_path).is_file()
            _state["image_id"] += 1
        logger.info("Image stored — %.1f KB PNG", len(b64) * 3 / 4 / 1024)
        return b64
    except FitsWriteError:
        # Callers must turn a failed science-file write into a failed exposure,
        # preserving the destination and OS error for remote diagnosis.
        raise
    except Exception as exc:
        logger.error("Image capture failed: %s", exc)
        # Issue #122: ImageReady with a requested science path must not fail
        # silently — surface a clear error so camera.error is set and the
        # operator knows fits_export never got a frame.
        if fits_path:
            raise RuntimeError(
                f"ImageReady but FITS download/write failed for '{fits_path}': {exc}"
            ) from exc
        return None


def _make_thumb(b64_full: str, max_px: int = 220) -> str:
    """Return a base64 PNG thumbnail, falling back to the original on error."""
    try:
        from PIL import Image as _PILImg
        raw = base64.b64decode(b64_full)
        img = _PILImg.open(io.BytesIO(raw))
        img.thumbnail((max_px, max_px))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return b64_full


def _store_history_image(
    target: str, exp_dur: float, binning: int,
    frame: int, total: int, b64_full: str,
) -> str:
    """Persist a captured frame in the in-memory history. Returns the image ID."""
    global _img_counter
    with _img_counter_lock:
        _img_counter += 1
        img_id = f"img_{_img_counter}"

    thumb = _make_thumb(b64_full)
    entry = {
        "id":      img_id,
        "target":  target,
        "ts":      time.strftime("%H:%M:%S"),
        "date":    time.strftime("%Y-%m-%d"),
        "exp_dur": round(exp_dur, 2),
        "binning": binning,
        "frame":   frame,
        "total":   total,
        "thumb":   thumb,
    }
    evicted_id: Optional[str] = None
    with _img_history_lock:
        _img_history.append(entry)
        if len(_img_history) > 400:
            evicted_id = _img_history.pop(0)["id"]
            with _img_full_lock:
                _img_full.pop(evicted_id, None)
    with _img_full_lock:
        _img_full[img_id] = b64_full
    _save_full_image_to_disk(img_id, b64_full)
    _save_history_to_disk()
    if evicted_id:
        _delete_image_from_disk(evicted_id)
    return img_id


# ── Image watcher ──────────────────────────────────────────────────────────────

_image_watcher: Optional[ImageWatcher] = None
_fits_export_watcher: Optional[ImageWatcher] = None

_SEESTAR_SMB_SHARE = "EMMC Images"


def _try_mount_seestar_smb(host: str) -> Optional[str]:
    """Mount the Seestar guest SMB share and return the mount path.

    Prefers a volume Finder/USB already mounted (EMMC Images or Seestar),
    because /Volumes is root-owned. Otherwise guest-mounts "EMMC Images"
    under the node data dir. The old share name "seestar" is not exported.
    """
    # The share name contains a space, which must be percent-encoded in the
    # SMB URL (mount_smbfs/cifs both take a URL, not a raw share name).
    share = urllib.parse.quote(_SEESTAR_SMB_SHARE)

    system = platform.system()
    if system == "Darwin":
        mount_point = str(_DATA_DIR / "mounts" / "seestar")
        smb_url     = f"//guest:@{host}/{share}"
        cmd         = ["mount_smbfs", "-N", smb_url, mount_point]
    elif system == "Linux":
        mount_point = str(_DATA_DIR / "mounts" / "seestar")
        smb_url     = f"//{host}/{share}"
        cmd         = ["mount", "-t", "cifs", smb_url, mount_point, "-o", "guest,uid=0,gid=0"]
    else:
        return None

    if os.path.ismount(mount_point):
        logger.debug("Seestar SMB already mounted at %s", mount_point)
        return mount_point

    try:
        os.makedirs(mount_point, exist_ok=True)
    except OSError as exc:
        logger.warning("Cannot create SMB mount point %s: %s", mount_point, exc)
        return None

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            logger.info("Seestar SMB share mounted at %s", mount_point)
            return mount_point
        logger.warning("SMB mount failed (rc=%d): %s", result.returncode, result.stderr.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("SMB mount error: %s", exc)
    return None


def _start_image_watcher_at(path: str) -> None:
    """(Re)start the ImageWatcher pointed at *path*."""
    global _image_watcher
    cfg           = _load_config()
    debounce      = float(cfg.get("image_watcher", {}).get("debounce_delay", 2.0))
    if _image_watcher is not None:
        _image_watcher.stop()
    _image_watcher = ImageWatcher(path, _on_new_fits, debounce)
    _image_watcher.start()
    with _state_lock:
        _state["image_watcher"]["enabled"]    = True
        _state["image_watcher"]["watch_path"] = path
    logger.info("Image watcher started at %s", path)
    _ensure_fits_export_watcher()


def _fits_export_dir() -> str:
    cfg = _load_config()
    return str((cfg.get("photometry", {}) or {}).get("fits_export", {})
               .get("export_dir", "fits_export") or "fits_export")


def _fits_already_photometered(path: str) -> bool:
    """Skip enhanced exports so watching fits_export does not loop."""
    try:
        from astropy.io import fits as _fits
        with _fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            hist = hdr.get("HISTORY", "")
            hist_s = " ".join(str(h) for h in hist) if isinstance(hist, list) else str(hist)
            if "Differential photometry" in hist_s:
                return True
            if hdr.get("DATE-BLD") and "The Telescope Net Node" in str(hdr.get("SWCREATE", "")):
                return True
    except Exception:
        return False
    return False


def _on_new_fits_export(info: dict) -> None:
    """Ingest manual / exported frames under fits_export/ (issue #70)."""
    path = info.get("path") or ""
    if not path or _fits_already_photometered(path):
        logger.debug("fits_export watcher skipping already-processed %s", path)
        return
    _on_new_fits(info)


def _ensure_fits_export_watcher() -> None:
    """Watch fits_export so manual frames enter photometry without MCP copy."""
    global _fits_export_watcher
    export_dir = _fits_export_dir()
    try:
        pathlib.Path(export_dir).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create fits_export dir %s: %s", export_dir, exc)
        return
    cfg = _load_config()
    debounce = float(cfg.get("image_watcher", {}).get("debounce_delay", 2.0))
    current = getattr(_fits_export_watcher, "_path", None) if _fits_export_watcher else None
    running = (_fits_export_watcher is not None
               and bool(getattr(_fits_export_watcher, "_running", False))
               and current == export_dir)
    if running:
        return
    if _fits_export_watcher is not None:
        try:
            _fits_export_watcher.stop()
        except Exception:
            pass
    _fits_export_watcher = ImageWatcher(export_dir, _on_new_fits_export, debounce)
    _fits_export_watcher.start()
    logger.info("fits_export photometry watcher started at %s", export_dir)


def _auto_mount_and_watch(host: str) -> None:
    """After connecting to a Seestar, mount its SMB share and start the watcher."""
    cfg    = _load_config()
    iw_cfg = cfg.get("image_watcher", {})
    if not iw_cfg.get("enabled", False):
        return
    mount_path = _try_mount_seestar_smb(host)
    if mount_path is None:
        return
    watch_path = seestar_smb.watch_dir(mount_path)
    current_path = iw_cfg.get("watch_path", "")
    watcher_running = _image_watcher is not None and os.path.isdir(current_path)
    if not watcher_running or current_path != watch_path:
        _start_image_watcher_at(watch_path)


def _fits_to_png_b64(path: str) -> Optional[str]:
    try:
        from astropy.io import fits
        import numpy as np
        from PIL import Image

        with fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            data = hdul[0].data

        if data is None:
            return None

        arr = np.array(data, dtype=np.float32)

        # Handle 3-D cubes (C, H, W) → (H, W) by taking the first plane
        if arr.ndim == 3:
            arr = arr[0]

        mn, mx = float(arr.min()), float(arr.max())
        if mx > mn:
            arr = (arr - mn) / (mx - mn) * 255.0
        arr = arr.clip(0, 255).astype(np.uint8)

        img = Image.fromarray(arr, mode="L")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()

    except Exception as exc:
        logger.error("FITS→PNG conversion failed: %s", exc)
        return None


def _on_new_fits(info: dict) -> None:
    path   = info["path"]
    header = info.get("header", {})
    kb     = info.get("size_kb", 0.0)

    obj     = header.get("OBJECT", "")
    exptime = header.get("EXPTIME") or header.get("EXPOSURE")
    filter_ = header.get("FILTER", "")

    parts = [f"{kb:.1f} KB"]
    if obj:
        parts.append(f"obj={obj}")
    if exptime:
        parts.append(f"exp={exptime}s")
    if filter_:
        parts.append(f"filter={filter_}")
    logger.info("FITS captured: %s  (%s)", os.path.basename(path), "  ".join(parts))

    b64 = _fits_to_png_b64(path)
    if b64:
        with _last_image_lock:
            global _last_image_b64
            _last_image_b64 = b64
        with _state_lock:
            _state["image_captured"] = True
            _state["image_id"]      += 1

    with _state_lock:
        _state["image_watcher"]["last_file"]  = os.path.basename(path)
        _state["image_watcher"]["last_header"] = header
    # Always report evidence here (covers the phot-disabled case); the
    # enqueue below also reports it so manual/API-only paths that never
    # flow through a watcher still register — observe_fits dedups by
    # sha256, so seeing the same frame twice does not double count it.
    _notify_commissioning_fits(path)

    # Optionally run photometry pipeline in background thread
    with _state_lock:
        phot_enabled = _state["photometry"]["enabled"]

    if phot_enabled:
        _enqueue_watcher_photometry(path)


def _maybe_aavso_submit(result: dict, cfg: dict) -> dict:
    """Submit to AAVSO unless this target was already submitted recently.

    Repeated submissions of the same target from the same node within a short
    window provide no additional value to AAVSO's database.  The minimum
    interval is configurable via aavso.min_submit_interval_hours (default 2 h).
    The whole check -> POST -> record sequence is serialised (issue #295) so
    the automatic worker and the manual /api/aavso/submit path cannot both
    post the same observation.
    """
    with _aavso_submit_lock:
        return _maybe_aavso_submit_locked(result, _refresh_aavso_policy(cfg))


def _refresh_aavso_policy(cfg: dict) -> dict:
    """Reload the AAVSO settings once the submit lock is held.

    The caller may have loaded config.yaml before waiting behind another
    submission. If the operator saved aavso.dry_run: true (or changed the
    observer code) during that wait, the newer settings win. A rehearsal
    frame's forced dry_run=True on the passed config is kept.
    """
    try:
        fresh = _load_config()
    except Exception as exc:
        logger.warning("Could not reload config before AAVSO submission: %s", exc)
        return cfg
    if not isinstance(fresh, dict):
        return cfg
    passed = dict(cfg.get("aavso") or {})
    merged = dict(fresh)
    aavso = dict(fresh.get("aavso") or {})
    if passed.get("dry_run"):
        aavso["dry_run"] = True
    merged["aavso"] = aavso
    return merged


def _maybe_aavso_submit_locked(result: dict, cfg: dict) -> dict:
    target = result.get("target_name", "")
    bjd    = float(result.get("bjd", 0.0))
    min_interval_bjd = float(
        cfg.get("aavso", {}).get("min_submit_interval_hours", 2.0)
    ) / 24.0

    with _state_lock:
        last_bjd = _state["aavso"]["recent_submissions"].get(target)
        accepted_bjds = list(_state["aavso"].setdefault("accepted_bjds", {}).get(target, []))
    known = ([last_bjd] if last_bjd is not None else []) + accepted_bjds

    # Spacing is checked in both directions: retrying an older point after a
    # newer one was accepted must still be suppressed when they are within the
    # interval, and a retry of an already-accepted older point must not post.
    nearest = min((abs(bjd - b) for b in known), default=None)
    if nearest is not None and nearest < min_interval_bjd:
        gap_min = nearest * 1440
        logger.info(
            "AAVSO submission skipped: %s already submitted %.0f min apart "
            "(min interval %.0f min) — increase aavso.min_submit_interval_hours to override",
            target, gap_min, min_interval_bjd * 1440,
        )
        return {
            "status": "skipped", "accepted": 0, "rejected": 0,
            "file_path": None, "response_path": None, "record_path": None,
            "message": f"duplicate suppressed: {target} submitted {gap_min:.0f} min ago",
        }

    sub = _aavso_submit(result, cfg)
    # Only gate retries on verified WebObs acceptance (#85). Statuses like
    # dry_run / audit / skipped / rejected must NOT populate recent_submissions
    # or operators see "duplicate suppressed" while AAVSO never received data.
    if sub.get("status") == "accepted":
        with _state_lock:
            prev = _state["aavso"]["recent_submissions"].get(target)
            _state["aavso"]["recent_submissions"][target] = (
                bjd if prev is None else max(prev, bjd))
            _state["aavso"].setdefault("accepted_bjds", {}).setdefault(
                target, []).append(bjd)
    return sub


def _read_exptime_s(fits_path: str) -> Optional[float]:
    """Best-effort EXPTIME (seconds) from a FITS header, or None."""
    try:
        from astropy.io import fits as _fits
        with _fits.open(fits_path, memmap=False,
                        ignore_missing_simple=True) as hdul:
            value = hdul[0].header.get("EXPTIME")
            return float(value) if value is not None else None
    except Exception:
        return None


def _auto_recenter_on_reject(cfg: dict, target: str, reason: str) -> bool:
    """False when ``photometry.auto_recenter_on_reject`` is off; logs the skip."""
    if (cfg.get("photometry") or {}).get("auto_recenter_on_reject", True):
        return True
    logger.warning(
        "%s on %s — auto recenter is off (photometry.auto_recenter_on_reject); "
        "leaving the frame rejected", reason, target,
    )
    _telemetry.event(
        "recenter_disabled", severity="info", target=target,
        detail={"reason": reason},
    )
    return False


def _handle_poor_quality_result(result: dict, fits_path: str, cfg: dict) -> None:
    """Issue #96: quality=poor must not just mean "try a longer exposure".

    A poor result is classified against the previous poor attempt on the
    same target (if any):

    - "collapse" (SNR near zero, or SNR got WORSE after a longer exposure)
      means a failed lock / empty or wrong field. The current pointing is
      abandoned, the mount is recentered on the named target/AUID using the
      existing centering primitive (the same one behind node_center_start /
      /api/center/run), and one more named frame is taken at the *original*
      exposure — not a longer one.
    - "borderline" (a real but faint star) is left alone: more integration
      time / more frames from the caller is fine, still subject to the
      unmodified quality gate in evaluate_quality().

    This never submits quality=poor to AAVSO and never touches the quality
    gate itself — _maybe_aavso_submit()/_aavso_submit() already refuse a
    "poor" flag on their own, so last_submission stays "skipped" here
    regardless of what this function does.
    """
    target = str(result.get("target_name") or "").strip()
    if not target or result.get("quality_flag") != "poor":
        return

    snr = float(result.get("snr", 0.0))
    exp_dur = _read_exptime_s(fits_path)

    with _poor_quality_lock:
        prior = _poor_quality_last.get(target)
        prior_snr = prior.get("snr") if prior else None
        prior_exp_dur = prior.get("exp_dur") if prior else None
        _poor_quality_last[target] = {"snr": snr, "exp_dur": exp_dur}
        retries_used = _poor_quality_retries.get(target, 0)

    from src.photometry import classify_snr_failure
    classification = classify_snr_failure(snr, exp_dur, prior_snr, prior_exp_dur)
    logger.info(
        "Quality=poor for %s: SNR=%.2f (prior=%s) exp=%ss (prior=%ss) → %s",
        target, snr, prior_snr, exp_dur, prior_exp_dur, classification,
    )
    if classification != "collapse":
        return  # borderline-faint: extra integration/frames is fine as-is
    if not _auto_recenter_on_reject(cfg, target, "SNR collapse"):
        return

    if retries_used >= _SNR_COLLAPSE_MAX_RETRIES:
        logger.warning(
            "SNR collapse on %s — auto recenter/retry budget (%d) already used "
            "this streak; leaving frame skipped rather than looping",
            target, _SNR_COLLAPSE_MAX_RETRIES,
        )
        return

    with _poor_quality_lock:
        _poor_quality_retries[target] = retries_used + 1

    _telemetry.event(
        "snr_collapse_detected", severity="warning", target=target,
        detail={"snr": snr, "exp_dur": exp_dur,
                "prior_snr": prior_snr, "prior_exp_dur": prior_exp_dur},
    )
    _recenter_and_retry_target(target, result, cfg, retry_exp_dur=prior_exp_dur or exp_dur)


def _config_target_coords(cfg: dict, target: str) -> tuple:
    """(ra_deg, dec_deg) from photometry.target, only if it describes *target*.

    A leftover config target (T CrB) must not steer a recenter for another star
    (issue #149).
    """
    tgt = (cfg.get("photometry") or {}).get("target") or {}
    names = {str(tgt.get(k) or "").strip().casefold() for k in ("name", "auid")} - {""}
    if names and target.strip().casefold() not in names:
        return None, None
    return tgt.get("ra_deg"), tgt.get("dec_deg")


def _schedule_target_coords(target: str) -> tuple:
    """(ra_deg, dec_deg) of the running schedule item, only if it is *target*.

    Issues #264/#275: after a schedule was aborted its last item's coordinates
    (TOI-4137 b) stayed in ``_sched_state`` and every later empty-field
    recenter for a manually exposed star (RX And, R And, Algol, R Aur, U Ari)
    slewed the mount to that stale field. Coordinates from the schedule count
    only while that schedule is running and its current item is this target.
    """
    with _sched_lock:
        running = bool(_sched_state.get("running")) and not _sched_state.get("cancelled")
        name = str(_sched_state.get("current_target") or "").strip()
        sra = _sched_state.get("current_ra")
        sdec = _sched_state.get("current_dec")
    if not running or sra is None or sdec is None:
        return None, None
    if not name or name.casefold() != str(target or "").strip().casefold():
        return None, None
    return float(sra) * 15.0, float(sdec)


def _handle_empty_field_rejection(rejection: dict, fits_path: str, cfg: dict) -> None:
    """Empty-field reject → same recenter+retry path as SNR collapse (#116).

    Photometry can reject *before* SNR/quality scoring with
    ``too_few_comparison_stars`` / ``no_comparison_stars`` /
    ``target_off_frame`` / ``pointing_model_off``
    (the 2026-09-13 T CrB signature: "no target/comparison stars in the field").
    Those never reach ``_handle_poor_quality_result``, so without this hook the
    night ends with ``last_submission`` null and no retry — exactly what #96's
    recenter path was meant to fix for SNR collapse.
    """
    from src.photometry import is_empty_field_rejection
    if not is_empty_field_rejection(rejection):
        return

    target = str(
        rejection.get("target_name")
        or ((cfg.get("photometry") or {}).get("target") or {}).get("name")
        or ""
    ).strip()
    if not target:
        logger.warning(
            "Empty-field rejection on %s but no target name — cannot recenter",
            os.path.basename(fits_path),
        )
        return
    if not _auto_recenter_on_reject(
            cfg, target, f"Empty-field reject ({rejection.get('reason_code')})"):
        return

    detail = rejection.get("detail") or {}
    # Prefer commanded coords carried on the rejection / config over FITS
    # mount pointing (which may already be Vega/Cygnus after an uncommanded slew).
    ra_deg = detail.get("ra_deg")
    dec_deg = detail.get("dec_deg")
    cfg_ra, cfg_dec = _config_target_coords(cfg, target)
    if ra_deg is None:
        ra_deg = cfg_ra
    if dec_deg is None:
        dec_deg = cfg_dec
    if ra_deg is None or dec_deg is None:
        sra_deg, sdec = _schedule_target_coords(target)
        if sra_deg is not None and sdec is not None:
            ra_deg, dec_deg = sra_deg, sdec
    if ra_deg is None or dec_deg is None:
        # Never fall back to whatever the mount or an old plan last pointed
        # at (#264/#275); without this target's own coordinates there is
        # nothing safe to recenter on, and the retry budget stays unspent.
        logger.warning(
            "Empty-field reject on %s but no coordinates for that target — "
            "not recentering",
            target,
        )
        _telemetry.event(
            "empty_field_recenter_skipped", severity="warning", target=target,
            detail={"reason": "no_target_coordinates",
                    "file": os.path.basename(fits_path)},
        )
        return

    with _poor_quality_lock:
        retries_used = _poor_quality_retries.get(target, 0)
        # Seed the streak so a later SNR-collapse on the same target shares
        # the one-retry budget rather than looping forever.
        _poor_quality_last.setdefault(target, {"snr": 0.0, "exp_dur": None})

    if retries_used >= _SNR_COLLAPSE_MAX_RETRIES:
        logger.warning(
            "Empty-field reject on %s — auto recenter/retry budget (%d) already "
            "used this streak; leaving frame skipped rather than looping",
            target, _SNR_COLLAPSE_MAX_RETRIES,
        )
        return

    with _poor_quality_lock:
        _poor_quality_retries[target] = retries_used + 1

    exp_dur = _read_exptime_s(fits_path)
    synthetic = {
        "target_name": target,
        "ra_deg": ra_deg,
        "dec_deg": dec_deg,
        "quality_flag": "poor",
        "snr": 0.0,
    }
    logger.warning(
        "Empty-field reject on %s (reason=%s) — aborting pointing and "
        "recentering before retrying (issue #116)",
        target, rejection.get("reason_code"),
    )
    _telemetry.event(
        "empty_field_recenter", severity="warning", target=target,
        detail={"reason_code": rejection.get("reason_code"),
                "ra_deg": ra_deg, "dec_deg": dec_deg,
                "file": os.path.basename(fits_path)},
    )
    _recenter_and_retry_target(target, synthetic, cfg, retry_exp_dur=exp_dur)


def _recenter_and_retry_target(target: str, result: dict, cfg: dict,
                               retry_exp_dur: Optional[float]) -> None:
    """Abort the dead pointing, recenter, and take one more named frame.

    Reuses `_run_centering_bg` — the same plate-solve/correct loop behind
    node_center_start / /api/center/run — rather than inventing new centering
    logic. Retakes the frame at the ORIGINAL exposure duration so a bad
    pointing doesn't just get a longer stare next time.

    Shared by SNR-collapse (#96) and empty-field (#116) reject paths.
    """
    # Starfront 2026-09-20/21: T CrB auto-recenter must not slew while
    # node_expose owns the camera (mid-expose Dec +61° / Error 1279 path).
    if _science_capture_active():
        logger.warning(
            "Recenter/retry for %s skipped — science capture active "
            "(refuse mid-expose hijack)",
            target,
        )
        return
    if _tel is None or _cam is None:
        logger.warning(
            "SNR collapse on %s but telescope/camera not connected — cannot recenter",
            target,
        )
        return

    ra_deg, dec_deg = _config_target_coords(cfg, target)
    if ra_deg is None or dec_deg is None:
        ra_deg = result.get("ra_deg")
        dec_deg = result.get("dec_deg")
    if ra_deg is None or dec_deg is None:
        logger.warning(
            "SNR collapse on %s but no target coordinates available — cannot recenter",
            target,
        )
        return

    # Same gates as a manual goto: no automatic motion after stand-down, or
    # toward a target below the horizon / outside the safety limits.
    if _stand_down_latched():
        logger.warning("Recenter for %s skipped — stood down", target)
        return
    rejection = _slew_rejection(float(ra_deg) / 15.0, float(dec_deg))
    if rejection is not None:
        logger.warning("Recenter for %s skipped — %s", target, rejection)
        return

    phot = cfg.get("photometry") or {}
    # A cancel sent before this recenter began is not for it. _expose_cancel is
    # cleared too, as a manual expose does, so an old abort does not eat this
    # run's retry frame.
    _recenter_retry_cancel.clear()
    _expose_cancel.clear()
    logger.warning(
        "SNR collapse on %s — aborting pointing and recentering before retrying", target,
    )
    try:
        _run_centering_bg(
            float(ra_deg), float(dec_deg),
            exposure_s=float(phot.get("centering_exposure_s", 3.0)),
            tolerance_arcmin=float(phot.get("centering_tolerance_arcmin", 2.0)),
            max_iterations=int(phot.get("centering_max_iterations", 5)),
            settle_s=float(phot.get("centering_settle_s", 2.0)),
        )
    except Exception as exc:
        logger.error("Recenter after SNR collapse failed for %s: %s", target, exc)
        return
    with _center_lock:
        center_result = _center_state.get("result") or {}
        center_error = _center_state.get("error")
    if center_error or not center_result.get("success"):
        logger.warning(
            "Retry exposure for %s skipped — recentering did not reach target%s",
            target, f": {center_error}" if center_error else "",
        )
        return

    if _recenter_retry_cancel.is_set():
        logger.warning("Retry exposure for %s skipped — centering was cancelled",
                       target)
        return
    exp_dur = float(retry_exp_dur or 30.0)
    safe_tgt = "".join(
        c if c.isalnum() or c in "-_ " else "_" for c in target
    ).strip()
    retry_path = str(
        pathlib.Path("data") / "fits" /
        f"{safe_tgt}_recenter_retry_{int(time.time())}.fits"
    )
    def _retry_cancelled() -> bool:
        # node_center_cancel or node_abort_exposure (#275).
        return _recenter_retry_cancel.is_set() or _expose_cancel.is_set()

    try:
        with _device_lock:
            if _retry_cancelled():
                logger.warning("Retry exposure for %s skipped — cancelled", target)
                return
            _cam.expose(duration=exp_dur, light=True, cancel_check=_retry_cancelled,
                        stop_check=_retry_cancelled)
            if _retry_cancelled():
                logger.warning("Retry exposure for %s cancelled — no frame written",
                               target)
                return
            _capture_image(fits_path=retry_path, exp_dur=exp_dur, target=target)
    except Exception as exc:
        from alpaca.camera import ExposureCancelled
        if isinstance(exc, ExposureCancelled):
            logger.warning("Retry exposure for %s cancelled — no frame written",
                           target)
            return
        logger.error("Retry exposure after recenter failed for %s: %s", target, exc)
        return

    if pathlib.Path(retry_path).exists():
        _enqueue_photometry(retry_path, target_name=target)
    else:
        logger.warning("Retry exposure for %s produced no FITS file", target)


def _frame_has_target(fits_path: str, cfg: dict) -> bool:
    """True when the frame (or config) names a target for differential
    photometry. Contributor-mode frames from NINA/ASIAIR capture dirs
    usually don't — they go down the full-frame survey path instead."""
    tgt = (cfg.get("photometry") or {}).get("target") or {}
    if str(tgt.get("name") or "").strip() or str(tgt.get("auid") or "").strip():
        return True
    try:
        from astropy.io import fits as _fits
        with _fits.open(fits_path, memmap=False,
                        ignore_missing_simple=True) as hdul:
            return bool(str(hdul[0].header.get("OBJECT", "")).strip())
    except Exception:
        return False


REHEARSAL_FITS_KEY = "TTNREHRS"


def _rehearsal_active() -> bool:
    """True while an AAVSO rehearsal (aavso_submission.preflight) is on."""
    try:
        return bool(_aavso_preflight(
            _load_config(), cloud_connected=_cloud is not None).get("rehearsal"))
    except Exception:
        return False


def _is_rehearsal_frame(fits_path: str) -> bool:
    """True for a frame or coadd saved during a rehearsal. Such a frame stays
    local whenever it is processed: no cloud upload and no live AAVSO post,
    even after a restart with the cloud on or dry_run off."""
    try:
        from astropy.io import fits as _fits
        with _fits.open(fits_path, memmap=False,
                        ignore_missing_simple=True) as hdul:
            return bool(hdul[0].header.get(REHEARSAL_FITS_KEY, False))
    except Exception:
        return False


def _maybe_report_characterization() -> None:
    """Ship the rolling measured-optics medians to the registry when due."""
    if _cloud is None:
        return
    try:
        from src import self_characterization
        report = self_characterization.maybe_report()
        if report:
            _cloud.submit_characterization(report)
    except Exception as exc:
        logger.debug("Characterization report skipped: %s", exc)


def _run_survey_only(fits_path: str, cfg: dict, *, local_only: bool = False) -> None:
    """Contributor path: no telescope, no plan, no target — just harvest
    every star in the frame and ship the source list to the cloud.
    ``local_only`` (a rehearsal frame) keeps the result off the cloud."""
    result = _run_survey_pipeline(fits_path, cfg)
    if not result:
        logger.info("Survey pipeline produced no result for %s",
                    os.path.basename(fits_path))
        return
    sources = result.pop("survey_sources", [])
    logger.info("Survey-only frame: %d sources from %s",
                len(sources), result.get("fits_file"))
    if local_only:
        return
    if _cloud is not None and sources:
        from src.calibration_identity import (response_descriptor, response_family,
                                              response_fingerprint, with_filter)
        fcfg = with_filter(cfg, result.get("physical_filter") or result.get("filter"))
        result["response_fingerprint"] = response_fingerprint(
            fcfg, str(getattr(_cloud, "_node_id", "") or ""))
        result["response_family"] = response_family(fcfg)
        result["response_descriptor"] = response_descriptor(
            fcfg, str(getattr(_cloud, "_node_id", "") or ""))
        result["gain"] = (cfg.get("photometry") or {}).get("gain")
        result["binning"] = (cfg.get("camera") or {}).get("binning", 1)
        result["_raw_fits_path"] = str(fits_path)
        _cloud.submit_survey(result, sources)
    _maybe_report_characterization()


#: Shortest exposure whose star shape says anything about tracking: below
#: this even a non-tracking alt-az mount leaves round stars (issue #261).
_TRAIL_CHECK_MIN_EXPOSURE_S = 2.0
#: At most one trailing warning event per this many seconds.
_TRAIL_EVENT_INTERVAL_S = 600.0
#: Monotonic time of the last trailing event; None until one is sent. Not 0.0:
#: time.monotonic() starts near zero after a reboot, so 0.0 would hold back
#: the first warning for up to _TRAIL_EVENT_INTERVAL_S after boot.
_trail_last_event_mono: Optional[float] = None


def _check_frame_trailing(fits_path: str) -> Optional[dict]:
    """Issue #261: notice when stars trail while the mount reports tracking.

    An alt-az Seestar with a wrong clock keeps reporting ``tracking: true``
    and steady RA/Dec while every star in a 4-10 s frame is a streak, so the
    mount's own readings cannot show it. The frame can. Never raises; the
    result is kept under ``_state["telescope"]["trailing"]`` for /api/status.
    """
    global _trail_last_event_mono
    try:
        from astropy.io import fits as _fits
        from src.photometry import _TRAILED_ELONGATION, _median_star_elongation

        hdr = _fits.getheader(fits_path, ignore_missing_simple=True)
        exposure = hdr.get("EXPTIME", hdr.get("EXPOSURE"))
        exposure = float(exposure) if exposure is not None else None
        if exposure is None or exposure < _TRAIL_CHECK_MIN_EXPOSURE_S:
            return None
        # Tracking as of capture/enqueue, not as of now: a backlogged frame can
        # reach this check long after the mount parked or started tracking.
        with _frame_tracking_lock:
            captured = _frame_tracking_key(fits_path) in _frame_tracking_at_capture
            tracking = _frame_tracking_at_capture.get(_frame_tracking_key(fits_path))
        with _state_lock:
            if not captured:  # frame never went through the queue: best effort
                tracking = _state["telescope"].get("tracking")
            site_time = copy.deepcopy(_state["telescope"].get("site_time")) or {}
        elongation = _median_star_elongation(fits_path)
        if elongation is None:
            return None
        trailed = elongation >= _TRAILED_ELONGATION
        result = {
            "file": os.path.basename(fits_path),
            "exposure_s": exposure,
            "elongation": round(elongation, 2),
            "trailed": trailed,
            "tracking_reported": tracking,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        if trailed and tracking:
            offset = site_time.get("clock_offset_s")
            result["message"] = (
                f"Stars are trailed (elongation {elongation:.1f}) in a "
                f"{exposure:g} s frame while the mount reports tracking: it is "
                "not actually tracking. Check the mount's clock and site "
                "(node_mount_site_time)"
                + (f"; its clock was {offset:+.1f} s off at the last check"
                   if isinstance(offset, (int, float)) else "")
                + ". Shorter exposures stay usable until it is fixed.")
            logger.warning("%s", result["message"])
            now = time.monotonic()
            if (_trail_last_event_mono is None
                    or now - _trail_last_event_mono >= _TRAIL_EVENT_INTERVAL_S):
                _trail_last_event_mono = now
                _telemetry.event(
                    "stars_trailing_while_tracking", severity="warning",
                    target=str(hdr.get("OBJECT") or ""),
                    detail={k: result[k] for k in
                            ("file", "exposure_s", "elongation")}
                    | {"clock_offset_s": offset})
                # Issue #261: a bad clock/site is the usual cause of trails
                # while the mount claims to track. Push the correct values
                # (including native Seestar clock recovery) once per warning.
                if _tel is not None:
                    try:
                        _sync_mount_site_time("stars_trailing")
                    except Exception as exc:  # noqa: BLE001 - keep the warning
                        logger.debug("Trailing-triggered clock sync failed: %s", exc)
        with _state_lock:
            _state["telescope"]["trailing"] = result
        return result
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block photometry
        logger.debug("Trailing check failed for %s: %s", fits_path, exc)
        return None


# Sky drift (issue #347). Two solved frames are compared only when they are
# this far apart in time, and the mount's readout stayed within this angle.
_DRIFT_MIN_GAP_S = 60.0
_DRIFT_MAX_GAP_S = 1800.0
_DRIFT_READOUT_TOLERANCE_DEG = 0.05
# Well above pointing and periodic error. The sky turns 0.25 deg/min, so a
# faster change is something moving the mount, not a failure to track.
_DRIFT_MIN_MOVE_DEG = 0.5
_DRIFT_MIN_RATE_DEG_PER_MIN = 0.05
_DRIFT_MAX_RATE_DEG_PER_MIN = 0.5
# A frame queued long after its exposure cannot be matched to a mount state.
_DRIFT_MAX_QUEUE_LAG_S = 180.0

_drift_reference: Optional[dict] = None
_drift_last_event_mono: Optional[float] = None


def _separation_deg(ra1_hours: float, dec1_deg: float,
                    ra2_hours: float, dec2_deg: float) -> float:
    d1, d2 = math.radians(dec1_deg), math.radians(dec2_deg)
    dra = math.radians((ra1_hours - ra2_hours) * 15.0)
    hav = (math.sin((d1 - d2) / 2.0) ** 2
           + math.cos(d1) * math.cos(d2) * math.sin(dra / 2.0) ** 2)
    return math.degrees(2.0 * math.asin(min(1.0, math.sqrt(hav))))


def _solved_frame_sample(fits_path: str, rejection: dict) -> Optional[dict]:
    """The solved centre, capture time and mount state of one frame, or None."""
    ra = rejection.get("solved_ra_hours")
    dec = rejection.get("solved_dec_deg")
    if ra is None or dec is None:
        return None
    with _frame_tracking_lock:
        mount = _frame_mount_at_capture.get(_frame_tracking_key(fits_path))
    if (not mount or mount.get("tracking") is not True
            or mount.get("slewing") is not False
            or mount.get("ra") is None or mount.get("dec") is None):
        return None
    from astropy.io import fits as _fits
    hdr = _fits.getheader(fits_path, ignore_missing_simple=True)
    observed = datetime.fromisoformat(str(hdr["DATE-OBS"]).rstrip("Z"))
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    lag = mount["queued_at"] - observed.timestamp()
    if not -5.0 <= lag <= _DRIFT_MAX_QUEUE_LAG_S:
        return None
    return {"file": os.path.basename(fits_path), "at": observed.timestamp(),
            "solved_ra_hours": float(ra), "solved_dec_deg": float(dec),
            "mount_ra_hours": float(mount["ra"]),
            "mount_dec_deg": float(mount["dec"]),
            "slew_gen": mount["slew_gen"]}


def _reset_sky_drift() -> None:
    global _drift_reference
    _drift_reference = None
    with _state_lock:
        _state["telescope"]["sky_drift"] = None


def _check_sky_drift(fits_path: str, rejection: dict) -> Optional[dict]:
    """Issue #347: notice the sky moving under a mount that claims to track.

    With tracking on, an unchanged RA/Dec readout and no slew in between, two
    solved frames must land on the same patch of sky. Report only: the cause
    may be inside the mount, so nothing is moved or synced. Never raises.
    """
    global _drift_reference, _drift_last_event_mono
    try:
        sample = _solved_frame_sample(fits_path, rejection)
        if sample is None:
            return None
        ref = _drift_reference
        if (ref is None or ref["slew_gen"] != sample["slew_gen"]
                or _separation_deg(
                    ref["mount_ra_hours"], ref["mount_dec_deg"],
                    sample["mount_ra_hours"], sample["mount_dec_deg"])
                > _DRIFT_READOUT_TOLERANCE_DEG):
            _drift_reference = sample
            return None
        gap = sample["at"] - ref["at"]
        if abs(gap) < _DRIFT_MIN_GAP_S:
            return None  # keep the older frame as the longer baseline
        _drift_reference = sample
        if not 0 < gap <= _DRIFT_MAX_GAP_S:
            return None
        moved = _separation_deg(
            ref["solved_ra_hours"], ref["solved_dec_deg"],
            sample["solved_ra_hours"], sample["solved_dec_deg"])
        rate = moved / (gap / 60.0)
        if not (moved >= _DRIFT_MIN_MOVE_DEG and _DRIFT_MIN_RATE_DEG_PER_MIN
                <= rate <= _DRIFT_MAX_RATE_DEG_PER_MIN):
            with _state_lock:
                _state["telescope"]["sky_drift"] = None
            return None
        result = {
            "moved_deg": round(moved, 3),
            "over_s": round(gap),
            "rate_deg_per_min": round(rate, 3),
            "frames": [ref["file"], sample["file"]],
            "solved_from": [ref["solved_ra_hours"], ref["solved_dec_deg"]],
            "solved_to": [sample["solved_ra_hours"], sample["solved_dec_deg"]],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "message": (
                f"The sky is moving under the telescope: solved frames moved "
                f"{moved:.2f}° in {gap / 60.0:.1f} min ({rate:.2f}°/min) while "
                "the mount reported tracking and an unchanged position. It is "
                "not tracking the sky, so a slew or mount sync is unlikely to "
                "hold. Check the telescope in the Seestar app or restart it."),
        }
        logger.warning("%s", result["message"])
        with _state_lock:
            _state["telescope"]["sky_drift"] = result
        now = time.monotonic()
        if (_drift_last_event_mono is None
                or now - _drift_last_event_mono >= _TRAIL_EVENT_INTERVAL_S):
            _drift_last_event_mono = now
            _telemetry.event(
                "sky_drift_while_tracking", severity="warning",
                detail={k: result[k] for k in
                        ("moved_deg", "over_s", "rate_deg_per_min",
                         "solved_from", "solved_to")})
        return result
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block photometry
        logger.debug("Sky drift check failed for %s: %s", fits_path, exc)
        return None


def _run_photometry_bg(fits_path: str, target_name: str | None = None,
                       auid: str | None = None,
                       ra_deg: float | None = None,
                       dec_deg: float | None = None) -> None:
    """Run the photometry pipeline in a background thread and store the result.

    ``target_name`` / ``auid`` override FITS OBJECT via config photometry.target
    so VSP receives a real star id (issues #89 / #79).

    ``ra_deg`` / ``dec_deg``, when supplied, are the *commanded* target
    coordinates (issue #116). They override both stale config coords and FITS
    RA/DEC written from a drifted mount pointing, so empty-field recenter
    aims at the named target rather than Vega/Cygnus.

    Returns ``(ok, reason)`` so the queue worker can dead-letter a frame
    that keeps failing (Starfront 2026-09-26); callers may ignore it.
    """
    outcome: tuple = (False, "pipeline returned no result")
    with _state_lock:
        _state["photometry"]["running"] = True
    try:
        _check_frame_trailing(fits_path)
        cfg = _load_config()
        override = _normalize_target_override(target_name)
        override_auid = _normalize_target_override(auid)
        # If the single override token looks like an AAVSO AUID and no separate
        # auid was supplied, treat it as AUID as well so catalog lookup +
        # _frame_has_target both see it.
        if override and not override_auid and _looks_like_auid(override):
            override_auid = override
        if override or override_auid or ra_deg is not None or dec_deg is not None:
            # Shallow-copy the nested photometry/target dicts so we do not mutate
            # the cached config object shared with other threads.
            phot = dict(cfg.get("photometry") or {})
            tgt = dict(phot.get("target") or {})
            if override:
                tgt["name"] = override
            if override_auid:
                tgt["auid"] = override_auid
            # Per-frame identity override must not keep coordinates from a
            # previous target in config.yaml (Codex P2 on #90) — unless the
            # caller supplied commanded coords for this frame (issue #116).
            if ra_deg is not None and dec_deg is not None:
                tgt["ra_deg"] = float(ra_deg)
                tgt["dec_deg"] = float(dec_deg)
            else:
                tgt.pop("ra_deg", None)
                tgt.pop("dec_deg", None)
            tgt["_explicit"] = True  # per-frame override beats header OBJECT
            phot["target"] = tgt
            cfg = dict(cfg)
            cfg["photometry"] = phot
            logger.info(
                "Photometry target override for %s: name=%r auid=%r ra=%s dec=%s",
                os.path.basename(fits_path), override or None, override_auid or None,
                ra_deg, dec_deg,
            )
        # A rehearsal frame stays local however it reaches the queue again:
        # AAVSO files are written as a dry run and nothing goes to the cloud.
        local_only = _is_rehearsal_frame(fits_path)
        if local_only:
            aavso_cfg = dict(cfg.get("aavso") or {})
            aavso_cfg["dry_run"] = True
            cfg = dict(cfg)
            cfg["aavso"] = aavso_cfg
            logger.info("Rehearsal frame %s: local files only",
                        os.path.basename(fits_path))
        if (cfg.get("photometry", {}).get("survey_enabled", False)
                and not _frame_has_target(fits_path, cfg)):
            _run_survey_only(fits_path, cfg, local_only=local_only)
            outcome = (True, None)
            return outcome
        # Prefer run_pipeline_ex so rejection stage/reason is auditable when the
        # frame fails after ASTAP (fallback WCS / comps / ZP) — issue #79.
        try:
            from src.photometry import run_pipeline_ex as _run_photometry_ex
            result, rejection = _run_photometry_ex(fits_path, cfg)
        except Exception:
            result = _run_photometry(fits_path, cfg)
            rejection = None
        expected = override or override_auid
        if expected:
            # Only refuse a *successful* measurement that ignored the override.
            # measured=None means the pipeline failed later (ASTAP/comps/ZP) —
            # the override was still applied to VSP identity (issue #79).
            if result is not None:
                measured = str(result.get("target_name") or "").strip()
                allowed = {x for x in (override, override_auid) if x}
                if measured not in allowed:
                    logger.error(
                        "Target override ignored for %s: requested=%r measured=%r "
                        "— refusing to treat as a valid measurement (issue #89)",
                        os.path.basename(fits_path), expected, measured,
                    )
                    _telemetry.event(
                        "photometry_override_ignored", severity="error",
                        detail={"file": os.path.basename(fits_path),
                                "requested": expected,
                                "measured": measured},
                    )
                    result = None
            elif rejection:
                logger.warning(
                    "Photometry rejected for %s after target override %r: "
                    "stage=%s reason=%s — %s",
                    os.path.basename(fits_path), expected,
                    rejection.get("stage"), rejection.get("reason_code"),
                    rejection.get("message"),
                )
        elif rejection:
            logger.warning(
                "Photometry rejected for %s: stage=%s reason=%s — %s",
                os.path.basename(fits_path),
                rejection.get("stage"), rejection.get("reason_code"),
                rejection.get("message"),
            )
        if rejection:
            drift = _check_sky_drift(fits_path, rejection)
            if drift:
                rejection["message"] = (
                    f"{rejection.get('message', '')} {drift['message']}".strip())
        elif result:
            with _state_lock:
                _state["telescope"]["sky_drift"] = None
        # Survey sources ride the result out of the pipeline but travel to the
        # cloud on their own endpoint — pop them before the result is stored in
        # dashboard state or the measurement payload (up to ~800 entries).
        survey_sources = result.pop("survey_sources", []) if result else []
        with _state_lock:
            _state["photometry"]["last_result"] = result
            if result:
                _state["photometry"]["last_rejection"] = None
                hist = _state["photometry"]["history"]
                hist.append({
                    "target_name":  result["target_name"],
                    "bjd":          result["bjd"],
                    "magnitude":    result["magnitude"],
                    "uncertainty":  result["uncertainty"],
                    "quality_flag": result["quality_flag"],
                    "sky_mag":      result.get("sky_mag"),
                })
                if len(hist) > 20:
                    del hist[:-20]
                recent = _state["photometry"].setdefault("recent_results", [])
                kept = dict(result)
                if local_only:
                    # Never lets a rehearsal frame be posted later by hand,
                    # even after dry_run is switched off (issue #295).
                    kept["_local_only"] = True
                recent.append(kept)
                if len(recent) > _RECENT_RESULTS_MAX:
                    del recent[:-_RECENT_RESULTS_MAX]
            elif rejection:
                # Always surface the rejection (override or not) so empty-field
                # nights are auditable and can trigger recenter (issue #116).
                _state["photometry"]["last_rejection"] = rejection
        if result:
            outcome = (True, None)
            logger.info(
                "Photometry: %s  mag=%.3f±%.3f  SNR=%.1f  quality=%s",
                result["target_name"], result["magnitude"],
                result["uncertainty"], result["snr"], result["quality_flag"],
            )
            if result.get("quality_flag") == "poor":
                _handle_poor_quality_result(result, fits_path, cfg)
            else:
                # A pass (or merely "acceptable") ends any collapse streak so
                # a later poor result on this target starts fresh (issue #96).
                tgt = str(result.get("target_name") or "").strip()
                if tgt:
                    with _poor_quality_lock:
                        _poor_quality_last.pop(tgt, None)
                        _poor_quality_retries.pop(tgt, None)
            export_cfg = cfg.get("photometry", {}).get("fits_export", {})
            if export_cfg.get("enabled", True):
                export_path = _export_fits(fits_path, result, cfg)
                with _state_lock:
                    _state["photometry"]["last_export"] = export_path
            if cfg.get("aavso", {}).get("observer_code", "").strip():
                sub = _maybe_aavso_submit(result, cfg)
                with _state_lock:
                    _state["aavso"]["last_submission"] = sub
                logger.info(
                    "AAVSO submission: status=%s accepted=%d rejected=%d — %s",
                    sub["status"], sub["accepted"], sub["rejected"], sub["message"],
                )
                # Upload the .txt file to the cloud regardless of submission status
                # so the operator can download and email it to observations@aavso.org
                if _cloud is not None and sub.get("file_path") and not local_only:
                    _cloud.upload_aavso_txt(sub["file_path"])
            if _cloud is not None and not local_only:
                from src.calibration_identity import response_fingerprint, with_filter
                fcfg = with_filter(cfg, result.get("physical_filter") or result.get("filter"))
                result["response_fingerprint"] = response_fingerprint(
                    fcfg, str(getattr(_cloud, "_node_id", "") or ""))
                _cloud.submit_measurement(
                    result, conditions=_cloud_conditions(), fits_path=fits_path)
                if survey_sources:
                    from src.calibration_identity import (response_descriptor, response_family,
                                                          response_fingerprint)
                    _cloud.submit_survey(
                        {
                            "bjd":        result.get("bjd"),
                            "filter":     result.get("filter"),
                            "zero_point": result.get("zero_point"),
                            "zp_scatter": result.get("zp_scatter"),
                            "fwhm":       result.get("fwhm"),
                            "airmass":    result.get("airmass"),
                            "fits_file":  result.get("fits_file"),
                            "date_obs":   result.get("date_obs"),
                            "item_id":    result.get("item_id"),
                            "processing_mode": "survey",
                            "_raw_fits_path": str(fits_path),
                            "response_fingerprint": response_fingerprint(
                                fcfg, str(getattr(_cloud, "_node_id", "") or "")),
                            "response_family": response_family(fcfg),
                            "response_descriptor": response_descriptor(
                                fcfg, str(getattr(_cloud, "_node_id", "") or "")),
                            "gain": (cfg.get("photometry") or {}).get("gain"),
                            "binning": (cfg.get("camera") or {}).get("binning", 1),
                        },
                        survey_sources,
                    )
                _maybe_report_characterization()
        else:
            outcome = (False, str((rejection or {}).get("reason_code")
                                  or (rejection or {}).get("message")
                                  or "pipeline returned no result")[:200])
            logger.warning("Photometry pipeline returned no result for %s",
                           os.path.basename(fits_path))
            _telemetry.event("photometry_failed", severity="warning",
                             detail={"file": os.path.basename(fits_path),
                                     "reason": (rejection or {}).get("reason_code")
                                               or "pipeline returned no result"})
            if rejection:
                _handle_empty_field_rejection(rejection, fits_path, cfg)
    except Exception as exc:
        outcome = (False, f"crashed: {exc}"[:200])
        logger.error("Photometry pipeline crashed: %s", exc)
        _telemetry.event("photometry_failed", severity="error",
                         detail={"file": os.path.basename(fits_path),
                                 "reason": str(exc)[:300]})
    finally:
        with _state_lock:
            _state["photometry"]["running"] = False
    return outcome


# ── Cloud communicator ─────────────────────────────────────────────────────────

_cloud: Optional[CloudCommunicator] = None
_commissioning: Optional[CommissioningManager] = None
_interrupt_queue: queue.Queue = queue.Queue()


def _cloud_conditions() -> dict:
    """Local conditions snapshot included with cloud heartbeats.

    Surfaced to members via the cloud API so the mobile app can show live
    node status without opening the Node Agent dashboard.
    """
    out: dict = {}
    # Which build is running, so the operator can see who has a fix.
    try:
        from src.app_version import current_version
        out["agent_version"] = current_version()
    except Exception:
        pass
    if _safety_mgr is not None:
        try:
            s = _safety_mgr.status()
            out["safe"] = s.get("safe")
            out["reason"] = s.get("reason", "")
            out["sun_elevation"] = s.get("sun_elevation")
            out["dawn_threshold"] = s.get("dawn_threshold")
            out["heartbeat_ok"] = s.get("heartbeat_ok")
        except Exception:
            pass
    with _sched_lock:
        out["schedule_running"] = _sched_state["running"]
        out["schedule_target"] = _sched_state.get("current_target", "")
        out["schedule_phase"] = _sched_state.get("current_phase", "")
        out["schedule_frame"] = _sched_state.get("current_frame", 0)
        out["schedule_frames"] = _sched_state.get("total_frames", 0)
        out["schedule_completed"] = _sched_state.get("completed", 0)
        out["schedule_total"] = _sched_state.get("total", 0)
        out["schedule_error"] = _sched_state.get("error")
    with _state_lock:
        out["photometry_enabled"] = _state["photometry"]["enabled"]
        out["telescope_connected"] = _state["telescope"].get("connected", False)
        out["camera_connected"] = _state["camera"].get("connected", False)
    try:
        cfg = _load_config()
        # Same default as _on_cloud_plan: a missing key means on.
        out["auto_run_plans"] = bool(cfg.get("cloud", {}).get("auto_run_plans", True))
    except Exception:
        pass
    if _cloud is not None:
        try:
            out["cloud_registered"] = bool(_cloud.status.get("registered"))
            out["last_plan_id"] = _cloud.status.get("last_plan_id")
            out["plan_items"] = _cloud.status.get("plan_items", 0)
            out["last_heartbeat_ok"] = _cloud.status.get("last_heartbeat_ok")
        except Exception:
            pass
    try:
        # Structured evidence: recent warning+ events, counters, disk space —
        # lands in the cloud's nodes.last_conditions so a remote operator can
        # see *why* a night failed without touching the member's machine.
        out["events"] = _telemetry.heartbeat_summary()
    except Exception:
        pass
    try:
        if _commissioning is not None:
            out["commissioning"] = _commissioning.status()
    except Exception:
        pass
    try:
        # Read-only status for the app -- there's deliberately no member
        # control over this (see _on_cloud_location): it's automatic.
        with _scan_lock:
            out["horizon_scan"] = {
                "running": _scan_state["running"],
                "have_result": _scan_state["result"] is not None,
                "error": _scan_state["error"],
            }
    except Exception:
        pass
    return out


def _cloud_telescope_specs() -> dict:
    """Live ALPACA hardware specs for the registration payload.

    Reads aperture/focal length off the connected telescope and pixel
    size/sensor/cooler off the camera, so *any* ALPACA-compatible rig registers
    with its real optics.  Returns {} when no device is connected (the catalog
    entry for the configured model is then used instead)."""
    from src.telescope_specs import detect_telescope_specs
    model = _load_config().get("observatory", {}).get("telescope", "")
    return detect_telescope_specs(_tel, _cam, fallback_model=model)


def _cloud_state() -> dict:
    """Second-scale live phase for the live fleet map + fast heartbeat.

    Maps the scheduler's internal phase to the cloud's live-state vocabulary and
    reports darkness/sky so the cloud knows, in seconds, which nodes are dark
    and observable (the pool reflow/reflex draw from). Read-only snapshot — never
    touches scheduler or safety state.
    """
    _PHASE_MAP = {
        "slewing": "slewing", "exposing": "exposing",
        "stacking": "stacking", "waiting": "idle",
        "done": "idle", "cancelled": "idle", "": "idle",
    }
    out: dict = {"phase": "idle"}
    is_dark = False
    if _safety_mgr is not None:
        try:
            s = _safety_mgr.status()
            sun = s.get("sun_elevation")
            thr = s.get("dawn_threshold")
            if isinstance(sun, (int, float)) and isinstance(thr, (int, float)):
                is_dark = sun < thr
            out["sky_clear"] = 1.0 if s.get("safe") else 0.0
            reason = str(s.get("reason", ""))
            if s.get("safe") is False and reason.startswith("cloud connection lost"):
                # This is a lost connection to our cloud *backend* server, not an
                # actual sky-weather signal — there's no real cloud sensor here.
                # "clouded" is reserved for a genuine weather-cloud event, so
                # report this dropout as "parked" instead of mislabeling it.
                out["phase"] = "parked"
        except Exception:
            pass
    out["is_dark"] = is_dark
    with _sched_lock:
        running = _sched_state.get("running")
        phase = _sched_state.get("current_phase", "")
        if running:
            out["phase"] = _PHASE_MAP.get(phase, "idle")
            out["target_name"] = _sched_state.get("current_target", "")
            idx = _sched_state.get("current_idx")
            if isinstance(idx, int) and idx >= 0:
                out["plan_item_idx"] = idx
    if out["phase"] == "idle" and not is_dark:
        out["phase"] = "daylight"
    if _work_starved.is_set() and is_dark:
        # Cloud reflow's detect_starved requires this explicit flag — an idle
        # phase alone races between plan items and means nothing.
        out["detail"] = {"work_starved": True}
    return out


_cloud_disconnect_since: Optional[float] = None
_cloud_disconnect_parked: bool = False


def _cloud_disconnect_monitor_loop() -> None:
    """Park the telescope when cloud heartbeats fail beyond the configured timeout."""
    global _cloud_disconnect_since, _cloud_disconnect_parked
    while True:
        time.sleep(30)
        try:
            _cloud_disconnect_tick()
        except Exception as exc:
            # This watchdog must survive anything (a corrupt config used to
            # kill it permanently and silently).
            logger.error("Cloud disconnect monitor tick failed: %s", exc)


def _cloud_disconnect_tick() -> None:
    """One evaluation of the cloud-disconnect park policy (called every 30 s)."""
    global _cloud_disconnect_since, _cloud_disconnect_parked
    cfg = _load_config().get("cloud", {})
    timeout = float(cfg.get("disconnect_park_timeout", 1800))
    if timeout <= 0 or _cloud is None or not _cloud.status.get("registered"):
        _cloud_disconnect_since = None
        _cloud_disconnect_parked = False
        return

    ok = _cloud.status.get("last_heartbeat_ok")
    if ok is True:
        if _cloud_disconnect_since is not None:
            logger.info("Cloud heartbeat restored — disconnect timer cleared")
        _cloud_disconnect_since = None
        _cloud_disconnect_parked = False
        return

    if ok is not False:
        return

    now = time.monotonic()
    if _cloud_disconnect_since is None:
        _cloud_disconnect_since = now
        logger.warning(
            "Cloud heartbeat failing — will park after %ds without contact",
            int(timeout),
        )
        return

    elapsed = now - _cloud_disconnect_since
    if elapsed < timeout or _cloud_disconnect_parked:
        return

    _cloud_disconnect_parked = True
    reason = f"cloud connection lost >{int(timeout)}s"
    logger.critical("Cloud disconnect timeout — emergency park (%s)", reason)
    _telemetry.event("cloud_disconnect_park", severity="critical",
                     detail={"timeout_s": int(timeout),
                             "last_error": str(_cloud.status.get("error") or "")[:200]})
    if _safety_mgr is not None:
        _safety_mgr.emergency_park(reason)
    elif _tel is not None:
        _on_safety_unsafe()

        def _park() -> None:
            try:
                with _device_lock:
                    _tel.park()
                logger.info("Park complete after cloud disconnect")
            except Exception as exc:
                logger.error("Park after cloud disconnect failed: %s", exc)

        threading.Thread(target=_park, daemon=True, name="cloud-disco-park").start()


# Set (per thread) while an operator-initiated resync/run is re-delivering the
# cloud plan, so ``_on_cloud_plan`` starts it even when ``cloud.auto_run_plans``
# is off. ``auto_run_plans`` only gates *unattended* start on plan arrival; an
# explicit "run tonight's schedule now" (MCP ``node_schedule_run`` /
# ``/api/schedule/resync``, ``tonight_accept``) must not be silently ignored.
_manual_plan_start = threading.local()


# ── Schedule abort latch (issue #259) ─────────────────────────────────────────
# ``node_schedule_abort`` used to cancel only the run in progress: 17 minutes
# later a cloud interrupt batch (13 items, TOI-4137 b first) started a new
# runner and slewed the mount off a directed SS Cyg stack. An abort now holds
# every unattended start (cloud plans and interrupts) until an operator starts
# a schedule again (node_schedule_run / resync), re-arms after a stand-down,
# tonight is accepted afresh, or the next local noon, whichever comes first.
_sched_abort_lock = threading.Lock()
_sched_abort_until: Optional[float] = None
_sched_abort_reason = ""
# Bumped on every abort so a batch the dispatcher already pulled off the queue
# is dropped even if the latch is cleared again before it would run.
_sched_abort_gen = 0
# Interrupts the dispatcher holds in memory while it waits for the scope; the
# queue alone undercounts them (issue #259 review).
_interrupt_dispatch_waiting = 0
_interrupt_dispatch_lock = threading.Lock()


def _next_local_noon(now: Optional[float] = None) -> float:
    """Epoch seconds of the next 12:00 local time after *now*.

    Built from the local calendar date with the DST flag left to the C
    library, so a daylight-saving change before noon does not shift it by an
    hour (issue #259 review).
    """
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now).date()
    for _ in range(3):
        noon = time.mktime((day.year, day.month, day.day, 12, 0, 0, 0, 0, -1))
        if noon > now:
            return noon
        day = day + timedelta(days=1)
    return now + 24 * 3600


def _set_sched_abort_latch(reason: str = "schedule aborted") -> None:
    global _sched_abort_until, _sched_abort_reason, _sched_abort_gen
    with _sched_abort_lock:
        _sched_abort_gen += 1
        _sched_abort_until = _next_local_noon()
        _sched_abort_reason = (reason or "schedule aborted")[:200]
    # Interrupts already waiting would otherwise run the moment the
    # dispatcher wakes.
    dropped = 0
    while True:
        try:
            _interrupt_queue.get_nowait()
            dropped += 1
        except queue.Empty:
            break
    logger.warning("Schedule abort latch ARMED (%s) — cloud plans and "
                   "interrupts will not start until a schedule is run again "
                   "(dropped %d queued interrupt(s))", _sched_abort_reason, dropped)
    _telemetry.event("schedule_abort_latched", severity="info",
                     detail={"reason": _sched_abort_reason,
                             "interrupts_dropped": dropped})


def _clear_sched_abort_latch(reason: str = "re-armed") -> None:
    global _sched_abort_until, _sched_abort_reason
    with _sched_abort_lock:
        was = _sched_abort_until is not None
        _sched_abort_until = None
        _sched_abort_reason = ""
    if was:
        logger.info("Schedule abort latch CLEARED (%s)", reason)


def _sched_abort_latched() -> bool:
    global _sched_abort_until, _sched_abort_reason
    with _sched_abort_lock:
        if _sched_abort_until is None:
            return False
        if time.time() >= _sched_abort_until:
            _sched_abort_until = None
            _sched_abort_reason = ""
            return False
        return True


def _sched_abort_generation() -> int:
    with _sched_abort_lock:
        return _sched_abort_gen


def _unattended_start_block_reason(source: str) -> Optional[str]:
    """Why an unattended cloud plan or interrupt must not take the mount now.

    None means it may start. Checked on arrival and again just before a
    queued interrupt runs (issue #259).
    """
    if _sched_abort_latched():
        return "the schedule was aborted; run it again to resume"
    if not _tonight_allows_observing():
        return (_tonight_intent().get("reason")
                or _tonight_intent().get("status")
                or "tonight intent says stop")
    if source == "interrupt":
        try:
            auto_run = bool(_load_config().get("cloud", {}).get("auto_run_plans", True))
        except Exception:
            auto_run = True
        if not auto_run:
            return "cloud.auto_run_plans is off"
    return None


def _directed_work_holder() -> Optional[str]:
    """What is driving the scope that an unattended interrupt must not take.

    A named client holding the control lock, or a capture, stack, centering
    run or autofocus in progress (issue #259: the interrupt runner slewed
    away from a running SS Cyg stack).
    """
    try:
        holder = _control_lock.holder()
    except Exception:
        holder = None
    if holder:
        return f"control lock held by {holder}"
    with _sched_lock:
        sched_running = bool(_sched_state.get("running"))
    # While a schedule runs, the camera's exposure is the schedule's own; the
    # dispatcher already waits for it to finish.
    if not sched_running and _science_capture_active():
        return "a science capture"
    with _stack_lock:
        if _stack_state.get("running"):
            return "a live stack"
    with _center_lock:
        if _center_state.get("running"):
            return "auto-centering"
    with _focus_lock:
        if _focus_state.get("running"):
            return "autofocus"
    return None


def _on_cloud_plan(items: list, contingencies: Optional[dict] = None) -> None:
    """A new observation plan arrived from the cloud.  Validate it with the
    same gate as /api/schedule/run; execute it only when auto_run_plans is on
    and no schedule is already running.  The plan's contingency alternates are
    stored (validated) for local gap/failure/end-of-plan fill."""
    valid, err = _validate_schedule_items(items)
    if err is not None:
        logger.warning("Cloud plan rejected by validator: %s", err)
        _telemetry.event("plan_rejected", severity="error",
                         detail={"reason": err, "items": len(items)})
        return
    blocked = _aavso_research_block_reason("cloud")
    if blocked:
        logger.error("Cloud plan refused — AAVSO not ready: %s", blocked)
        _telemetry.event("plan_rejected", severity="error",
                         detail={"reason": blocked[:300], "items": len(valid),
                                 "aavso_preflight": True})
        # Surface on schedule status so MCP/node_aavso/dashboard see it without
        # starting a runner that immediately exits.
        with _sched_lock:
            if not _sched_state["running"]:
                _sched_state["error"] = blocked
                _sched_state["current_phase"] = "blocked_aavso"
                _sched_state["source"] = "cloud"
                _sched_state["total"] = len(valid)
                _sched_state["completed"] = 0
        # _poll_plan already consumed this plan_id into _last_plan_id; rearm so
        # the owner fixing aavso.* in config.yaml gets a retry on the next poll
        # instead of needing a new plan id or an agent restart (Codex P1).
        if _cloud is not None:
            try:
                _cloud.rearm_plan_delivery()
            except Exception:
                _cloud._last_plan_id = None
            _cloud.status["plan_pending_review"] = False
            _cloud.status["aavso_blocked"] = True
        return
    _store_alternates(contingencies or {})
    _work_starved.clear()
    _telemetry.event("plan_received", severity="info",
                     detail={"items": len(valid)})
    # Stand-down / decline must win over auto_run_plans. Otherwise abort +
    # stand_down parks the mount, then the next cloud plan poll starts a new
    # runner that unparks via _sched_prepare_mount before the per-item tonight
    # check (Starfront 2026-09-15: schedule status cancelled but mount slewing).
    if not _tonight_allows_observing():
        reason = (_tonight_intent().get("reason")
                  or _tonight_intent().get("status")
                  or "tonight intent says stop")
        logger.warning("Cloud plan received (%d items) — not observing tonight "
                       "(%s); leaving plan idle until resume/accept",
                       len(valid), reason)
        if _cloud is not None:
            _cloud.status["plan_pending_review"] = True
            # _poll_plan already consumed this plan_id; rearm so resume/accept
            # can redeliver the same plan without a fresh plan_id (Codex P1).
            try:
                _cloud.rearm_plan_delivery()
            except Exception:
                _cloud._last_plan_id = None
        _telemetry.event("plan_deferred_stood_down", severity="warning",
                         detail={"items": len(valid), "reason": str(reason)[:200]})
        return
    cfg = _load_config()
    manual_start = bool(getattr(_manual_plan_start, "active", False))
    if manual_start:
        _clear_sched_abort_latch("schedule started by an operator")
    elif _sched_abort_latched():
        logger.warning("Cloud plan received (%d items) — the schedule was aborted "
                       "(%s); not starting it until a schedule is run again",
                       len(valid), _sched_abort_reason)
        if _cloud is not None:
            _cloud.status["plan_pending_review"] = True
            try:
                _cloud.rearm_plan_delivery()
            except Exception:
                _cloud._last_plan_id = None
        _telemetry.event("plan_deferred_aborted", severity="info",
                         detail={"items": len(valid)})
        return
    if (not manual_start
            and not cfg.get("cloud", {}).get("auto_run_plans", True)):
        logger.warning("Cloud plan received (%d items) — auto_run_plans is off, "
                        "node will NOT observe until this is enabled or the "
                        "plan is started manually from the dashboard", len(valid))
        if _cloud is not None:
            _cloud.status["plan_pending_review"] = True
        _telemetry.event("plan_deferred_auto_run_off", severity="warning",
                         detail={"items": len(valid)})
        return
    if _cloud is not None:
        _cloud.status["plan_pending_review"] = False
        _cloud.status["aavso_blocked"] = False
    with _sched_lock:
        if _sched_state["running"]:
            # A newer cloud plan supersedes an older one that hasn't actually
            # started observing yet (still waiting for darkness or a start
            # time).  An actively exposing schedule is never pre-empted here.
            if (_sched_state.get("source") == "cloud"
                    and _sched_state.get("current_phase")
                    in ("starting", "waiting_for_dark", "waiting")):
                logger.info("New cloud plan supersedes the waiting one — replacing")
                _sched_state["cancelled"] = True
            else:
                logger.info("Cloud plan received but a schedule is already "
                            "running — not starting it")
                return
    # If we superseded, give the old runner a moment to unwind.
    for _ in range(100):
        with _sched_lock:
            if not _sched_state["running"]:
                break
        time.sleep(0.1)
    with _sched_lock:
        if _sched_state["running"]:
            logger.warning("Previous schedule did not stop — new plan not started")
            return
    threading.Thread(
        target=_run_schedule_bg, args=(valid,),
        kwargs={"source": "cloud", "wait_for_dark": True},
        daemon=True, name="sched-runner-cloud",
    ).start()
    logger.info("Cloud plan started: %d observations", len(valid))


def _choose_interrupt_exposure(mag: Optional[float]) -> tuple:
    """Pick (expDur, expCount) for an interrupt target sized to its magnitude."""
    max_exp = 30.0
    if mag is None:
        mag = 13.0
    if mag < 9.0:
        dur, total_min = 5.0, 5.0
    elif mag < 11.0:
        dur, total_min = 10.0, 8.0
    elif mag < 13.0:
        dur, total_min = 15.0, 12.0
    else:
        dur, total_min = 30.0, 20.0
    dur = min(dur, max_exp)
    count = max(5, int(round(total_min * 60.0 / dur)))
    return dur, count


def _on_cloud_interrupt(item: dict) -> None:
    """Handle a cloud interrupt: build a schedule item and queue it."""
    name = item.get("name", "Unknown")
    ra   = item.get("ra")   # decimal hours (cloud sends this alongside ra_deg)
    dec  = item.get("dec")  # degrees
    mag  = item.get("mag")
    time_critical = bool(item.get("time_critical", True))

    if ra is None or dec is None:
        logger.warning("Interrupt %s missing ra/dec — skipping", name)
        return

    exp_dur, exp_count = _choose_interrupt_exposure(mag)
    sched_item = {
        "target":   name,
        "ra":       float(ra),
        "dec":      float(dec),
        "expDur":   exp_dur,
        "expCount": exp_count,
        "binning":  1,
        "notes":    f"interrupt: {item.get('reason', '')}",
        "item_id": item.get("item_id", ""),
        "starts_at_utc": item.get("starts_at_utc", ""),
        "latest_start_utc": item.get("latest_start_utc", ""),
        "task_type": item.get("task_type", "science"),
        "campaign_id": item.get("campaign_id", ""),
        "priority": item.get("priority", 0),
        "filter": item.get("filter", ""),
    }

    # Interrupts drive the mount exactly like plan items — hold them to the
    # same coordinate/exposure bounds instead of trusting the payload.
    valid, err = _validate_schedule_items([sched_item])
    if err is not None:
        logger.warning("Interrupt %s rejected by validator: %s", name, err)
        _telemetry.event("interrupt_rejected", severity="warning",
                         target=name, detail={"reason": err})
        return
    sched_item = valid[0]

    blocked = _unattended_start_block_reason("interrupt")
    if blocked:
        logger.warning("Interrupt %s not queued — %s", name, blocked)
        _telemetry.event("interrupt_dropped", severity="info", target=name,
                         detail={"reason": str(blocked)[:200]})
        return

    logger.warning("Interrupt queued: %s (%.1fs × %d, time_critical=%s)",
                   name, exp_dur, exp_count, time_critical)
    _work_starved.clear()   # new work arrived — no longer starved
    # Stamp the abort generation it was accepted under (#259 review): an
    # abort after this point makes it stale even if the hold is cleared again
    # before the dispatcher reaches it.
    sched_item["_abort_gen"] = _sched_abort_generation()
    _interrupt_queue.put_nowait(sched_item)

    if time_critical:
        holder = _directed_work_holder()
        if holder:
            # Never pre-empt directed work (issue #259); the dispatcher waits.
            logger.warning("Interrupt %s waits — %s is driving the scope",
                           name, holder)
            return
        with _sched_lock:
            if _sched_state["running"]:
                logger.warning("Pre-empting running schedule for %s", name)
                _sched_state["cancelled"] = True


_INTERRUPT_WAIT_POLL_S = 1.0


def _dispatch_interrupt_batch(items: list) -> bool:
    """Run one batch of queued interrupts once nothing else drives the scope.

    Returns True when the batch ran. Issue #259: the batch is dropped if the
    schedule was aborted, tonight stood down or ``cloud.auto_run_plans`` is
    off, checked on arrival and again after every wait, and it never starts
    while a schedule, a directed capture, a stack, centering, autofocus or a
    control-lock holder has the scope.
    """
    global _interrupt_dispatch_waiting
    gen = _sched_abort_generation()
    # Items without a stamp (direct callers) take the generation now.
    items = [dict(it, _abort_gen=it.get("_abort_gen", gen)) for it in items]
    with _interrupt_dispatch_lock:
        _interrupt_dispatch_waiting = len(items)
    try:
        return _dispatch_interrupt_batch_locked(items, gen)
    finally:
        with _interrupt_dispatch_lock:
            _interrupt_dispatch_waiting = 0


def _dispatch_interrupt_batch_locked(items: list, gen: int) -> bool:
    global _interrupt_dispatch_waiting
    waiting_on = None
    while True:
        blocked = _unattended_start_block_reason("interrupt")
        if not blocked:
            current = _sched_abort_generation()
            stale = [it for it in items if it.get("_abort_gen") != current]
            if stale:
                logger.info("Interrupt dispatcher: dropping %d item(s) queued "
                            "before an abort", len(stale))
                _telemetry.event("interrupt_dropped", severity="info",
                                 detail={"items": len(stale),
                                         "reason": "queued before an abort"})
                items = [it for it in items if it.get("_abort_gen") == current]
                with _interrupt_dispatch_lock:
                    _interrupt_dispatch_waiting = len(items)
                if not items:
                    return False
        if blocked:
            logger.info("Interrupt dispatcher: dropping %d item(s) — %s",
                        len(items), blocked)
            _telemetry.event("interrupt_dropped", severity="info",
                             detail={"items": len(items),
                                     "reason": str(blocked)[:200]})
            return False
        with _sched_lock:
            busy = "a running schedule" if _sched_state["running"] else None
        busy = busy or _directed_work_holder()
        if not busy:
            logger.info("Interrupt dispatcher: running %d interrupt "
                        "observation(s)", len(items))
            # The batch is no longer waiting once the runner has it; the
            # schedule status shows it as the running schedule instead.
            with _interrupt_dispatch_lock:
                _interrupt_dispatch_waiting = 0
            outcome = _run_schedule_bg(items, source="interrupt",
                                       wait_for_dark=True)
            if outcome != "held":
                return outcome != "aborted"
            # Directed work (or another schedule) took the scope while the
            # runner waited for darkness or a reconnect: keep the batch and
            # wait for it to finish rather than lose it (#259 review).
            busy = "directed work that started while the runner waited"
            with _interrupt_dispatch_lock:
                _interrupt_dispatch_waiting = len(items)
        if busy != waiting_on:
            logger.info("Interrupt dispatcher: %d item(s) waiting — %s",
                        len(items), busy)
            waiting_on = busy
        time.sleep(_INTERRUPT_WAIT_POLL_S)


def _interrupt_dispatcher_loop() -> None:
    """Daemon thread: wait for queued interrupt observations and run them."""
    while True:
        item = _interrupt_queue.get()          # block until one arrives
        items = [item]
        while not _interrupt_queue.empty():    # drain any that piled up
            try:
                items.append(_interrupt_queue.get_nowait())
            except queue.Empty:
                break
        try:
            _dispatch_interrupt_batch(items)
        except Exception:
            logger.exception("Interrupt dispatcher: batch failed")


# ── Safety manager ─────────────────────────────────────────────────────────────

_safety_mgr: Optional[SafetyManager] = None


# Generation for Safety stop banners written into _state["error"].
# Incremented on each trip so a stale safe snapshot cannot clear a newer stop
# that landed between status() and acquiring _state_lock (Codex review #57).
_safety_error_gen = 0


def _clear_safety_stop_if_current(safety_snap: dict, *, gen_at_check: int) -> None:
    """Clear a Safety stop banner only if no newer trip landed since gen_at_check.

    Caller must hold _state_lock. ``safety_snap`` is a prior status() result;
    we still refuse to clear when ``_safety_error_gen`` advanced, because that
    means `_on_safety_unsafe` wrote a fresher stop after the snapshot was taken.
    """
    if not safety_snap.get("safe"):
        return
    if _safety_error_gen != gen_at_check:
        return
    err = str(_state.get("error") or "")
    if err.startswith("Safety stop:"):
        _state["error"] = None


def _on_safety_unsafe() -> None:
    global _safety_error_gen
    reason = _safety_mgr.status()["reason"] if _safety_mgr else "unknown"
    # Wind down any in-flight work so the emergency park (which runs lock-free)
    # isn't fighting a scheduled slew/exposure for the device.
    _expose_cancel.set()
    with _sched_lock:
        if _sched_state["running"]:
            _sched_state["cancelled"] = True
    with _state_lock:
        _safety_error_gen += 1
        _state["error"] = f"Safety stop: {reason}"
    logger.critical("Safety manager triggered: %s", reason)
    # Dawn and evening-twilight parks are routine; anything else is an
    # emergency worth flagging.
    routine = is_twilight_stop_reason(reason)
    _telemetry.event("emergency_park", severity="info" if routine else "critical",
                     detail={"reason": reason})


# ── Horizon scan state ────────────────────────────────────────────────────────

_scan_lock  = threading.Lock()
_scan_state: dict = {
    "running":       False,
    "cancelled":     False,
    "directions":    [],   # list of 12 dicts: {az, status, horizon_alt, steps, cloud_suspect}
    "result":        None, # [[alt, az], …] on completion
    "error":         None,
    "cloud_warning": False, # >40% of completed directions had 0 stars at top altitude
    "cloud_abort":   False, # scan terminated early due to widespread cloud cover
    "cloud_dirs":    0,     # count of directions flagged as cloud-suspected
}


# ── Autofocus state ───────────────────────────────────────────────────────────

_focus_lock  = threading.Lock()
_focus_state: dict = {
    "running":    False,
    "cancelled":  False,
    "samples":    [],    # list of {position, fwhm} measured so far
    "current":    0,     # 1-based index of position being measured
    "total":      0,     # total positions in the sweep
    "result":     None,  # AutofocusResult.as_dict() on success
    "error":      None,
    "focuser_restored": None,  # False: failed run could not confirm restore
    # Focuser position before the last sweep started; POST /api/focus/move
    # with restore=true goes back there (issue #292).
    "start_position": None,
    "restore_error": None,  # why the last restore failed, when it did
}


def _forget_focus_restore_target() -> None:
    """A recorded start position belongs to the focuser it was read from."""
    with _focus_lock:
        _focus_state["start_position"] = None
        _focus_state["focuser_restored"] = None
        _focus_state["restore_error"] = None


def _run_autofocus_bg(
    exposure_s: float,
    step_size: int,
    steps_per_side: int,
    settle_s: float,
    samples_per_point: int,
    min_position: Optional[int],
    max_position: Optional[int],
    run_id: Optional[int] = None,
) -> None:
    """Background thread: sweep the focuser and drive it to best focus.

    run_id is the ownership token reserved at admission; only the owning
    run may publish progress or its terminal status.
    """
    with _focus_lock:
        if run_id is None:
            run_id = int(_focus_state.get("run_id") or 0) + 1
            _focus_state["run_id"] = run_id
            _focus_state["running"] = False  # initialised just below
        elif _focus_state.get("run_id") != run_id:
            return
        else:
            run_id = run_id  # admission already initialised this run's state
        if _focus_state.get("run_id") == run_id and not _focus_state.get("running"):
            _focus_state.update({
                "focuser_restored": None, "restore_error": None,
                "running": True, "cancelled": False, "samples": [],
                "current": 0, "total": 0, "result": None, "error": None,
            })

    def _owns() -> bool:
        return _focus_state.get("run_id") == run_id
    with _state_lock:
        _state["focuser"]["autofocus_running"] = True

    def _cancelled() -> bool:
        with _focus_lock:
            return _focus_state["cancelled"]

    def _progress(sample, index, total) -> None:
        with _focus_lock:
            _focus_state["current"] = index
            _focus_state["total"]   = total
            _focus_state["samples"].append({
                "position": sample.position,
                "fwhm": round(sample.fwhm, 2) if sample.fwhm is not None else None,
            })

    try:
        with _device_lock:
            try:
                start_pos = int(_foc.position())
            except Exception:
                start_pos = None
            with _focus_lock:
                if _owns():
                    _focus_state["start_position"] = start_pos
            result = autofocus_device(
                _foc, _cam,
                exposure_s=exposure_s,
                step_size=step_size,
                steps_per_side=steps_per_side,
                settle_s=settle_s,
                samples_per_point=samples_per_point,
                min_position=min_position,
                max_position=max_position,
                cancel_check=_cancelled,
                progress_cb=_progress,
            )
        with _focus_lock:
            if _owns():
                _focus_state["result"]  = result.as_dict()
                _focus_state["error"]   = None
                _focus_state["focuser_restored"] = None
                _focus_state["start_position"] = result.start_position
                _focus_state["running"] = False
        with _state_lock:
            _state["focuser"]["position"] = result.best_position
        logger.info("Autofocus finished — best position %d", result.best_position)
    except AutofocusCancelled as exc:
        with _focus_lock:
            if _owns():
                _focus_state["error"]   = "cancelled"
                _focus_state["running"] = False
                # Say whether the focuser is back where it started, so a
                # cancelled run never leaves its position unknown (#292).
                _focus_state["focuser_restored"] = getattr(exc, "restored", None)
                _focus_state["restore_error"] = getattr(exc, "restore_error", None)
                if getattr(exc, "start_position", None) is not None:
                    _focus_state["start_position"] = exc.start_position
        logger.warning("Autofocus cancelled by user: %s", exc)
    except (AutofocusError, Exception) as exc:
        with _focus_lock:
            if not _owns():
                return
            _focus_state["error"]   = str(exc)
            _focus_state["running"] = False
            # Distinguish "no measurement, focuser restored" from "no
            # measurement and the focuser position is unconfirmed".
            _focus_state["focuser_restored"] = getattr(exc, "restored", None)
            _focus_state["restore_error"] = getattr(exc, "restore_error", None)
            if getattr(exc, "start_position", None) is not None:
                _focus_state["start_position"] = exc.start_position
        logger.error("Autofocus failed: %s", exc)
    finally:
        with _focus_lock:
            if _owns():
                with _state_lock:
                    _state["focuser"]["autofocus_running"] = False


# ── Auto-centering (plate-solve goto refinement) state ────────────────────────

_center_lock  = threading.Lock()
_center_state: dict = {
    "running":    False,
    "cancelled":  False,
    "target_ra_deg":   None,   # degrees
    "target_dec_deg":  None,   # degrees
    "target_ra_hours": None,   # same target, in hours (issue #265)
    "iterations": [],     # list of CenterIteration dicts
    "result":     None,   # CenterResult.as_dict() on completion
    "error":      None,
    "run_id":     0,      # bumped when a run starts; /api/center/run returns it
    # Issue #264: what the run is doing now, and since when, so a run that
    # makes no progress says where it is stuck.
    "phase":      "idle",  # starting | slewing | exposing | solving | iteration_done | done
    "phase_since": None,   # unix time the phase began
    "state":      "idle",  # idle | running | cancelling | done
}

# Issue #264: a run whose current step (slew, exposure or solve) has gone
# this long without moving on is stopped with a reason (one 2026-12-10 run
# sat >15 min with no iterations until it was cancelled by hand).
_CENTER_STALL_TIMEOUT_S = 600.0

# Issue #275: node_center_cancel / node_abort_exposure also stop the one
# retry frame that an automatic recenter takes after it finishes.
_recenter_retry_cancel = threading.Event()


def _center_phase_reset() -> dict:
    return {"phase": "starting", "phase_since": time.time(),
            "state": "running", "stall_reason": None, "mount_stopped": None}


def _confirm_mount_stopped(timeout_s: float = 5.0) -> Optional[bool]:
    """After a cancelled centering run, check the mount really stopped (#275).

    True: the mount reports Slewing=False (after an AbortSlew if it was still
    moving). False: it is still moving or AbortSlew failed. None: the mount
    cannot say. Only True lets a cancel answer ``stopped: true``.
    """
    tel = _tel
    if tel is None:
        return None

    def _slewing() -> Optional[bool]:
        try:
            # The raw value: a null Slewing is unknown, not "stopped".
            state = tel.slewing_state()
            return state if isinstance(state, bool) else None
        except Exception as exc:  # noqa: BLE001 - unknown, not "stopped"
            logger.debug("Could not read Slewing after centering cancel: %s", exc)
            return None

    moving = _slewing()
    if moving is None:
        return None
    if not moving:
        return True
    try:
        tel.abort_slew()
    except Exception as exc:  # noqa: BLE001 - report, the mount may still move
        logger.error("AbortSlew failed after centering cancel: %s", exc)
        return False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.25)
        moving = _slewing()
        if moving is None:
            return None
        if not moving:
            return True
    logger.error("Mount still reports Slewing=True after centering cancel")
    return False


def _set_center_phase(phase: str) -> None:
    with _center_lock:
        if not _center_state.get("running"):
            return
        _center_state["phase"] = phase
        _center_state["phase_since"] = time.time()


def _center_stall_watchdog(run_id: int, stall_s: float) -> None:
    """Stop a centering run whose current step makes no progress (#264).

    The run cannot be killed from outside, so the watchdog cancels it (the
    run checks between steps, and a slew in flight is aborted) and records
    why. It never marks the run idle itself: that stays with the run's own
    thread, so a second run cannot start while the first still drives the
    mount.
    """
    while True:
        time.sleep(min(5.0, max(0.5, stall_s / 10.0)))
        with _center_lock:
            if _center_state.get("run_id") != run_id or not _center_state.get("running"):
                return
            since = _center_state.get("phase_since") or time.time()
            phase = _center_state.get("phase") or "running"
            stalled_for = time.time() - float(since)
            if stalled_for < stall_s or _center_state.get("cancelled"):
                continue
            reason = (f"Auto-centering stopped: no progress for "
                      f"{stalled_for:.0f}s while {phase}")
            _center_state["cancelled"] = True
            _center_state["stall_reason"] = reason
            _center_state["state"] = "cancelling"
            # The recenter's retry frame is part of the same stalled run. Set
            # under the lock so the retry cannot start in between.
            _recenter_retry_cancel.set()
        logger.error("%s — cancelling the run", reason)
        _telemetry.event("centering_stalled", severity="warning",
                         detail={"phase": phase, "stalled_s": round(stalled_for)})


def _claim_center_run(target_ra_deg: float, target_dec_deg: float) -> Optional[int]:
    """Mark a centering run as started and return its run_id, or None if one
    is already running. Call with _center_lock held.

    /api/center/run does this before starting the thread, so a status read
    right after the request already shows this run (an agent polling for
    running=False used to read the idle state, or the last run's result, as
    this run's outcome), and two quick requests can't both start a thread.
    """
    if _center_state["running"]:
        return None
    run_id = int(_center_state.get("run_id") or 0) + 1
    _center_state.update({
        "running": True, "cancelled": False,
        "target_ra_deg": target_ra_deg, "target_dec_deg": target_dec_deg,
        "target_ra_hours": target_ra_deg / 15.0,
        "iterations": [], "result": None, "error": None,
        "run_id": run_id, **_center_phase_reset(),
    })
    return run_id


class _LockedDeviceProxy:
    """Wrap a device so ``_device_lock`` is held only for each individual call,
    not for the whole (possibly minutes-long) centering session.

    ``center_on_target_device`` interleaves brief device calls (slew, expose,
    read) with an ASTAP/astrometry.net solve that can run for a long time and
    touches no hardware. Holding ``_device_lock`` across the entire call
    starves every other device-command route (park, slew, expose, schedule)
    for the whole centering run — see issue #45.
    """

    # Max seconds to wait for _device_lock before giving up. A normal
    # slew/expose/park call is seconds; if some other route is holding the
    # lock this long it is stuck, not merely busy — without this bound, a
    # deadlocked lock holder left centering's background thread parked in
    # lock.acquire() forever: running:true with iterations:[] and no error,
    # requiring a restart to clear (issue #79).
    LOCK_TIMEOUT_S = 120.0

    def __init__(self, target, before_call: Optional[dict] = None,
                 after_call: Optional[dict] = None):
        self._target = target
        # name -> fn(*args, **kwargs), run before the call / after a
        # successful one while the lock is held, so bookkeeping stays in step
        # with the device even when the call fails part way through.
        self._before_call = before_call or {}
        self._after_call = after_call or {}

    def __getattr__(self, name):
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr

        def _locked_call(*args, **kwargs):
            from alpaca.platesolve import CenteringError

            if not _device_lock.acquire(timeout=self.LOCK_TIMEOUT_S):
                raise CenteringError(
                    f"Auto-centering timed out after {self.LOCK_TIMEOUT_S:.0f}s "
                    f"waiting for the device lock to call {name}() — another "
                    "operation appears to be stuck holding it."
                )
            try:
                hook = self._before_call.get(name)
                if hook is not None:
                    hook(*args, **kwargs)
                result = attr(*args, **kwargs)
                hook = self._after_call.get(name)
                if hook is not None:
                    hook(*args, **kwargs)
                return result
            finally:
                _device_lock.release()

        return _locked_call


def _run_centering_bg(
    target_ra_deg: float,
    target_dec_deg: float,
    exposure_s: float,
    tolerance_arcmin: float,
    max_iterations: int,
    settle_s: float,
    claimed_run_id: Optional[int] = None,
) -> None:
    """Background thread: slew → plate-solve → correct until target is centered.

    ``claimed_run_id`` is set when the caller already marked the run started
    with _claim_center_run; otherwise this marks it.
    """
    if claimed_run_id is None:
        with _center_lock:
            # Same ownership check as /api/center/run: a manual expose that
            # reserved the camera keeps it (issue #116).
            with _state_lock:
                if _state["camera"].get("exposing"):
                    raise RuntimeError("Science capture active — refusing "
                                       "centering (issue #116)")
            claimed_run_id = int(_center_state.get("run_id") or 0) + 1
            _center_state.update({
                "running": True, "cancelled": False,
                "target_ra_deg": target_ra_deg, "target_dec_deg": target_dec_deg,
                "target_ra_hours": target_ra_deg / 15.0,
                "iterations": [], "result": None, "error": None,
                "run_id": claimed_run_id, **_center_phase_reset(),
            })
    try:
        stall_s = float((_load_config().get("centering") or {}).get(
            "stall_timeout_s", _CENTER_STALL_TIMEOUT_S))
    except (TypeError, ValueError, AttributeError):
        stall_s = _CENTER_STALL_TIMEOUT_S
    if stall_s > 0:
        threading.Thread(target=_center_stall_watchdog,
                         args=(claimed_run_id, stall_s),
                         daemon=True, name="auto-center-watchdog").start()
    try:
        _center_run_body(target_ra_deg, target_dec_deg, exposure_s,
                         tolerance_arcmin, max_iterations, settle_s)
    except Exception as exc:
        # Anything raised before the solver loop (a bad config, an import)
        # still ends the run with a reason instead of leaving it unexplained.
        with _center_lock:
            if (_center_state.get("run_id") == claimed_run_id
                    and _center_state.get("error") is None
                    and _center_state.get("result") is None):
                _center_state["error"] = f"Auto-centering crashed: {exc}"
        logger.error("Auto-centering crashed: %s", exc, exc_info=True)
    finally:
        # A cancelled run (user, watchdog or failed AbortSlew) checks that the
        # mount really stopped before it reports itself done, so a cancel never
        # answers "stopped" while the mount still drives to the target (#275).
        with _center_lock:
            was_cancelled = (_center_state.get("run_id") == claimed_run_id
                             and bool(_center_state.get("cancelled")))
            succeeded = bool((_center_state.get("result") or {}).get("success"))
        mount_stopped = _confirm_mount_stopped() if was_cancelled else (
            True if succeeded else None)
        # The only place a run ends. Checking the run id keeps a finished run
        # from marking a newer one idle.
        with _center_lock:
            if _center_state.get("run_id") == claimed_run_id:
                _center_state["mount_stopped"] = mount_stopped
                if was_cancelled and mount_stopped is not True:
                    # Keep the failed or unconfirmed stop in the run's own
                    # record (#275).
                    base = _center_state.get("error") or "Auto-centering cancelled"
                    why = ("the mount did not confirm it stopped "
                           "(AbortSlew failed or it still reports Slewing)"
                           if mount_stopped is False else
                           "the mount could not confirm it stopped "
                           "(no Slewing reading)")
                    _center_state["error"] = f"{base}; {why}"[:500]
                _center_state["running"] = False
                _center_state["phase"] = "done"
                _center_state["phase_since"] = time.time()
                _center_state["state"] = "done"


def _center_run_body(
    target_ra_deg: float,
    target_dec_deg: float,
    exposure_s: float,
    tolerance_arcmin: float,
    max_iterations: int,
    settle_s: float,
) -> None:
    from alpaca.platesolve import (
        BlankFrameError, CenteringCancelled, CenteringError,
        center_on_target_device,
    )

    cfg      = _load_config()
    phot     = cfg.get("photometry", {}) or {}
    solver_type = str(phot.get("solver", "astap")).strip().lower()
    solver_path = str(
        phot.get("solve_field_path", "solve-field")
        if solver_type == "astrometry"
        else phot.get("astap_path", "astap")
    )
    radius   = float(phot.get("astap_search_radius", 10))

    def _cancelled() -> bool:
        with _center_lock:
            return _center_state["cancelled"]

    def _progress(it) -> None:
        _set_center_phase("iteration_done")
        with _center_lock:
            # Unit-labelled keys only (issue #265): "commanded_ra": 34.45
            # could not be told apart from a directed slew in hours.
            _center_state["iterations"].append({
                "iteration": it.iteration,
                "commanded_ra_deg": round(it.commanded_ra, 5),
                "commanded_dec_deg": round(it.commanded_dec, 5),
                "slew_ra_hours": getattr(it, "slew_ra_hours", None),
                "slew_dec_deg": getattr(it, "slew_dec_deg", None),
                "solved_ra_deg": round(it.solved_ra, 5) if it.solved_ra is not None else None,
                "solved_dec_deg": round(it.solved_dec, 5) if it.solved_dec is not None else None,
                "solved_ra_hours": (None if it.solved_ra is None
                                    else round(it.solved_ra / 15.0, 5)),
                "error_arcmin": round(it.error_arcmin, 3) if it.error_arcmin is not None else None,
                "solve_error": getattr(it, "solve_error", None),
            })

    # Issue #79: running:true with iterations:[] stuck forever. "running" is
    # cleared in _run_centering_bg's finally, the only place that ends a run,
    # so it is cleared whichever path is taken here, and a run that has
    # already ended can't clear the flag of a newer one.
    try:
        # Each centering goto becomes the pointing a later manual expose
        # guards, in mount coordinates: after an offset correction the mount
        # sits away from the sky target on purpose. Without this the expose
        # kept the previous /api/slew target, saw the mount "leave" it at once
        # and reslewed back there, shooting the old field under this name.
        # Forget the old record before each goto or sync: a goto can move
        # the mount and then fail its completion read, and a sync moves the
        # mount's coordinate frame. Either way the old record is stale; with
        # none, the expose guards the live position. A goto that completes
        # records its own coordinates.
        def _before_goto(*a, **k):
            _set_center_phase("slewing")
            _forget_commanded_slew()

        mount = _LockedDeviceProxy(
            _tel,
            before_call={
                "slew_to_coordinates": _before_goto,
                "sync_to_coordinates": lambda *a, **k: _forget_commanded_slew(),
            },
            after_call={
                "slew_to_coordinates": lambda ra_h, dec, *a, **k:
                    _remember_commanded_slew(
                        ra_h, dec, label="center",
                        sky_ra_h=target_ra_deg / 15.0,
                        sky_dec_deg=target_dec_deg, verified=False),
            })
        camera = _LockedDeviceProxy(
            _cam,
            before_call={"expose": lambda *a, **k: _set_center_phase("exposing")},
            after_call={"image_array": lambda *a, **k: _set_center_phase("solving")})
        result = center_on_target_device(
            mount, camera,
            target_ra_deg, target_dec_deg,
            exposure_s=exposure_s,
            tolerance_arcmin=tolerance_arcmin,
            max_iterations=max_iterations,
            settle_s=settle_s,
            solver=solver_type,
            solver_path=solver_path,
            search_radius=radius,
            pixel_scale=float(phot.get("pixel_scale") or 0) or None,
            fallback_search_radius=float(
                phot.get("astap_fallback_search_radius", 60)),
            sync_on_large_error=(
                (cfg.get("centering", {}) or {}).get("sync_on_large_error") is True),
            cancel_check=_cancelled,
            progress_cb=_progress,
        )
        with _center_lock:
            _center_state["result"] = result.as_dict()
            # Why the run gave up early, where status readers look (#348).
            if not result.success and result.message:
                _center_state["error"] = result.message
        if result.success:
            _confirm_centered_record()
            logger.info("Auto-centering succeeded — target centered within %.2f′",
                        result.error_arcmin)
        else:
            logger.warning("Auto-centering finished without reaching tolerance")
    except (CenteringCancelled, ExposureCancelled) as exc:
        # A cancel that lands during the centering exposure surfaces as
        # ExposureCancelled; it is the same cancel, stall reason included.
        # Keep a failed AbortSlew from the slew's own cancel in the record
        # (#275 review): CenteringCancelled wraps it as its cause.
        abort_failure = None
        cause = exc.__cause__
        while cause is not None:
            if "AbortSlew failed" in str(cause):
                abort_failure = str(cause)
                break
            cause = cause.__cause__
        with _center_lock:
            stall = _center_state.get("stall_reason")
            base = stall or "cancelled"
            _center_state["error"] = (f"{base}; {abort_failure}"
                                      if abort_failure else base)[:500]
        if stall:
            logger.error("%s", stall)
        else:
            logger.warning("Auto-centering cancelled by user")
    except BlankFrameError as exc:
        _record_blank_frame(exc.report)
        with _center_lock:
            _center_state["error"] = str(exc)
        logger.error("Auto-centering stopped: %s", exc)
    except CenteringError as exc:
        # A clean, reportable failure — includes real ASTAP solve
        # failures like "No solution found!" (issue #79), not just the
        # missing-binary/bad-path cases from issues #63/#76.
        with _center_lock:
            _center_state["error"] = str(exc)
        logger.error("Auto-centering failed: %s", exc)
    except Exception as exc:
        with _center_lock:
            _center_state["error"] = f"Auto-centering crashed: {exc}"
        logger.error("Auto-centering crashed: %s", exc, exc_info=True)


# ── Live stacking state ───────────────────────────────────────────────────────

_stack_lock  = threading.Lock()
_stacker: Optional[LiveStacker] = None
_stack_preview_b64: Optional[str] = None
_stack_state: dict = {
    "running":         False,
    "cancelled":       False,
    "frames_target":   0,
    "frames_stacked":  0,
    "frames_total":    0,
    "frames_rejected": 0,
    "last_offset":     [0.0, 0.0],
    "snr_gain":        0.0,
    "error":           None,
    "finished":        False,
    # Issue #294: say why a stack is not growing instead of sitting at 0/N.
    "status":          "idle",
    "waiting_on":      None,
    "frames_failed":   0,
    "last_reason":     None,
    "last_error":      None,
}

# Issue #294: give up on a live stack whose frames keep failing to capture,
# or that cannot get the camera, instead of sitting at 0/N for the night.
_STACK_MAX_CONSECUTIVE_CAPTURE_FAILURES = 3
_STACK_DEVICE_WAIT_MIN_S = 120.0


def _stack_device_holder() -> Optional[str]:
    """Best-effort name of the run that is holding the camera/mount."""
    try:
        with _focus_lock:
            if _focus_state.get("running"):
                return "autofocus"
        with _center_lock:
            if _center_state.get("running"):
                return "auto-centering"
        with _scan_lock:
            if _scan_state.get("running"):
                return "horizon scan"
        with _sched_lock:
            if _sched_state.get("running"):
                return "schedule"
        if _manual_expose_owns_camera():
            return "manual exposure"
    except Exception:
        pass
    return None


def _acquire_device_for_stack(cancelled, budget_s: Optional[float]) -> bool:
    """Take _device_lock for one stack frame without hanging forever.

    Polls so a stop request still lands while another run (autofocus, a
    centering run) holds the camera, and publishes what the stack is waiting
    on (issue #294: a stack sat at 0/12 behind a stuck autofocus with no
    reason shown). Returns False when cancelled or the budget ran out.
    """
    if _device_lock.acquire(blocking=False):
        return True
    start = time.monotonic()
    holder = _stack_device_holder()
    logger.warning("Live stacking: waiting for the camera (held by %s)",
                   holder or "another operation")
    with _stack_lock:
        _stack_state["status"] = "waiting_for_camera"
        _stack_state["waiting_on"] = holder or "another operation"
    try:
        while True:
            if cancelled():
                return False
            if _device_lock.acquire(timeout=0.5):
                return True
            if budget_s is not None and time.monotonic() - start >= budget_s:
                return False
            now_holder = _stack_device_holder()
            if now_holder and now_holder != holder:
                holder = now_holder
                with _stack_lock:
                    _stack_state["waiting_on"] = holder
    finally:
        with _stack_lock:
            if _stack_state.get("status") == "waiting_for_camera":
                _stack_state["status"] = "running"
                _stack_state["waiting_on"] = None


# How long a live stack holds for a lost telescope/camera link (issue #266).
_STACK_LINK_WAIT_S = 600.0


def _stack_wait_for_link(cancelled) -> bool:
    """Hold a live stack while the telescope or camera link is down (#266).

    Returns True once the link is back (or was never lost), False if it
    stayed down for _STACK_LINK_WAIT_S or the stack was cancelled. While it
    waits the stack's status says so, instead of capturing blind frames that
    time out and count as failures.
    """
    if not _link_lost or _manual_disconnect:
        return True
    lost = ", ".join(sorted(_link_lost))
    logger.warning("Live stacking: %s unreachable — pausing up to %.0f s",
                   lost, _STACK_LINK_WAIT_S)
    with _stack_lock:
        _stack_state["status"] = "waiting_for_link"
        _stack_state["waiting_on"] = f"{lost} link"
    deadline = time.monotonic() + _STACK_LINK_WAIT_S
    while (_link_lost and not _manual_disconnect and not cancelled()
           and time.monotonic() < deadline):
        time.sleep(1.0)
    restored = not _link_lost or _manual_disconnect
    with _stack_lock:
        _stack_state["waiting_on"] = None
        if restored and not cancelled():
            _stack_state["status"] = "running"
    if restored and not cancelled():
        logger.info("Live stacking: link restored — resuming")
    return restored and not cancelled()


def _commanded_slew_start_record() -> tuple:
    """One read of the command record for a stack start (#260).

    Returns ``(sky_ra_h, sky_dec, unverified, goto)``: the sky coordinates
    _commanded_sky_radec would give, whether the record is an unverified
    centering goto (whose coordinates must not be exported), and the
    ``(ra_h, dec_deg, ts)`` goto snapshot. Reading both from one record keeps
    a goto sent between two reads from mixing two targets.
    """
    with _state_lock:
        last = dict(_state.get("last_commanded_slew") or {})
    unverified = bool(last.get("unverified"))
    sky_ra = last.get("sky_ra", last.get("ra"))
    sky_dec = last.get("sky_dec", last.get("dec"))
    goto = None
    try:
        ts = float(last.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    fresh = time.time() - ts <= _COMMANDED_SLEW_MAX_AGE_S
    if fresh and last.get("ra") is not None and last.get("dec") is not None:
        try:
            goto = (float(last["ra"]), float(last["dec"]), ts)
        except (TypeError, ValueError):
            goto = None
    if unverified:
        # An unverified centering goto never gives the stack sky coordinates,
        # however old the record is: centering was never confirmed (#260).
        return None, None, True, goto
    if not fresh or sky_ra is None or sky_dec is None:
        return None, None, False, goto
    try:
        return float(sky_ra), float(sky_dec), False, goto
    except (TypeError, ValueError):
        return None, None, False, goto


# How long a stack waits for a same-field re-centring goto to settle (#260).
_STACK_NUDGE_SETTLE_S = 30.0
# Reads of the mount's position before a stack's first frame (#260).
_STACK_ANCHOR_READS = 3


def _commanded_slew_snapshot() -> Optional[tuple]:
    """(ra_h, dec_deg, ts) of the last commanded goto, mount frame, or None.

    Unlike _commanded_sky_radec this is what the mount itself was told, and it
    carries the goto's timestamp so a stack can tell a new goto from the one
    it started under.
    """
    with _state_lock:
        last = _state.get("last_commanded_slew") or {}
        ra, dec = last.get("ra"), last.get("dec")
        ts = last.get("ts") or 0.0
    if ra is None or dec is None:
        return None
    try:
        ra, dec, ts = float(ra), float(dec), float(ts)
    except (TypeError, ValueError):
        return None
    if time.time() - ts > _COMMANDED_SLEW_MAX_AGE_S:
        return None
    return ra, dec, ts


def _stack_left_target(start_goto: Optional[tuple],
                       ref_ra_h: Optional[float],
                       ref_dec: Optional[float],
                       settled: Optional[dict] = None) -> Optional[str]:
    """Why the stack's field is no longer the one it started on, or None.

    Issue #260: a cloud interrupt slewed to TOI-4137 b in the middle of an
    SS Cyg stack, and the coadd was exported as SS Cyg with TOI-4137 b's
    coordinates. A stack belongs to one field, so it ends when a new goto is
    sent somewhere else, when the mount starts slewing, or when the mount's
    reading moves more than the pointing tolerance from where it was at the
    stack's first frame (``ref_ra_h``/``ref_dec``). ``start_goto`` is the
    commanded goto that was current when the stack started, if any.
    ``settled`` (kept by the caller across checks) records a same-field nudge
    that has already finished, so a later slew is not mistaken for it.
    """
    now = _commanded_slew_snapshot()
    nudged = False
    if now is not None and (start_goto is None or now[2] != start_goto[2]):
        # A goto was sent after the stack started. A small re-centring nudge
        # on the same field is fine; a goto elsewhere is not.
        if start_goto is not None:
            base_ra, base_dec = start_goto[0], start_goto[1]
        else:
            base_ra, base_dec = ref_ra_h, ref_dec
        if (base_ra is None or base_dec is None
                or _pointing_off_target(now[0], now[1], base_ra, base_dec)):
            return (f"a goto to RA {now[0]:.4f} h Dec {now[1]:+.4f}\u00b0 was "
                    f"sent during the stack")
        nudged = True
        if settled is not None and settled.get("ts") == now[2]:
            # This nudge already settled; motion now is something else.
            nudged = False
    if _tel is None:
        return None
    try:
        slewing = _tel.is_slewing() is True
    except Exception:
        slewing = False
    if slewing and nudged:
        # A same-field nudge is sent with begin_slew and returns before the
        # mount stops: pause until it settles rather than end the stack.
        deadline = time.monotonic() + _STACK_NUDGE_SETTLE_S
        while slewing and time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                slewing = _tel.is_slewing() is True
            except Exception:
                slewing = False
            latest = _commanded_slew_snapshot()
            if latest is not None and latest[2] != now[2]:
                # Another goto arrived while waiting: judge it afresh.
                return _stack_left_target(start_goto, ref_ra_h, ref_dec,
                                          settled)
    if nudged and not slewing and settled is not None:
        # The nudge has finished (ALPACA reports Slewing from the moment an
        # async goto returns), so any later motion is not this nudge.
        settled["ts"] = now[2]
    if slewing:
        return "the mount started slewing"
    if ref_ra_h is None or ref_dec is None:
        return None
    ra_h, dec = _read_mount_radec()
    if ra_h is None or dec is None:
        return None
    if _pointing_off_target(ra_h, dec, ref_ra_h, ref_dec):
        return (f"the mount reads RA {ra_h:.4f} h Dec {dec:+.4f}\u00b0, more "
                f"than {_POINTING_TOLERANCE_DEG:.0f}\u00b0 from where the "
                f"stack started")
    return None


def _stack_hold_for_link(cancelled, is_science_capture: bool) -> bool:
    """_stack_wait_for_link, but an unattended science capture keeps waiting.

    _run_imaging_block holds "imaging running" until dawn, a stand-down or
    unsafe conditions and never checks whether its stacking worker has ended,
    so a worker that gave up after one wait would leave a night that reports
    capturing and takes no frames, even once the link is back (#266 review).
    The controller ends the wait by setting the cancel flag; a preview stack
    still gives up after one wait.
    """
    ok = _stack_wait_for_link(cancelled)
    while not ok and is_science_capture and not cancelled():
        ok = _stack_wait_for_link(cancelled)
    return ok


def _run_stacking_bg(
    n_frames: int,
    exposure_s: float,
    preview_every: int,
    *,
    export_science: bool = True,
    target_name: str | None = None,
    enqueue_photometry: bool = True,
    is_science_capture: bool = False,
) -> None:
    """Background thread: capture N sub-frames and live-stack them.

    *is_science_capture* is True when this stacking run **is** the science
    capture (the unattended imaging handoff), not a preview deferring to one.
    ``_science_capture_active()`` reports True for the whole handoff via
    ``_imaging_state["running"]`` (issues #116/#120/#123/#131/#135 need that,
    to keep the mount-hijack guards up), so this run must not also gate
    itself on that same flag -- it would see itself as the conflict and stop
    after its very first frame.

    When *export_science* is True (issue #132 / Starfront 2026-09-20), write
    the coadd under fits_export/ and optionally enqueue photometry so faint
    targets can reach the AAVSO SNR gate via √N gain. Default True so MCP
    ``start_stacking`` / imaging handoff produce a science FITS path without
    an explicit flag (export_science:false / export_path:null was blocking
    SS Cyg coadd nights).
    """
    global _stacker, _stack_preview_b64

    stacker = LiveStacker()
    stacker.filter_name = None  # read under _device_lock at the first frame
    # The field this stack is of (issue #260): the commanded sky position now,
    # or else the mount's own reading at the first frame. The export's RA/DEC
    # come from here, not from whatever goto was sent last.
    # One read of the command record, so the field's coordinates and the
    # goto it is judged against come from the same command. A failed
    # centering's unverified goto gives no coordinates, and the mount's
    # reading does not stand in for it: that field was never confirmed.
    stack_ra_h, stack_dec, field_unverified, start_goto = \
        _commanded_slew_start_record()
    stacker.sky_ra_h, stacker.sky_dec = stack_ra_h, stack_dec
    stacker.field_unverified = field_unverified
    # A same-field nudge that has finished, so a later slew is not taken for it.
    nudge_settled: dict = {}
    stacker.target_name = target_name
    # The mount's own position at the first frame is the reference for "did
    # the mount leave?", alongside the goto current when the stack started.
    ref_ra_h, ref_dec = None, None
    ref_read = False
    with _stack_lock:
        _stacker = stacker
        _stack_preview_b64 = None
        _stack_state.update({
            "running": True, "cancelled": False, "frames_target": n_frames,
            "frames_stacked": 0, "frames_total": 0, "frames_rejected": 0,
            "last_offset": [0.0, 0.0], "snr_gain": 0.0,
            "error": None, "finished": False,
            "export_path": None, "export_science": bool(export_science),
            "status": "running", "waiting_on": None, "frames_failed": 0,
            "last_reason": None, "last_error": None,
            "target_name": target_name,
            "field_ra_h": stack_ra_h, "field_dec": stack_dec,
            "left_target": None,
        })

    def _cancelled() -> bool:
        with _stack_lock:
            return _stack_state["cancelled"]

    # An unattended imaging handoff waits as long as it has to; a stack
    # someone asked for gives up rather than sitting at 0/N (issue #294).
    device_wait_s = (None if is_science_capture else
                     max(_STACK_DEVICE_WAIT_MIN_S, 2.0 * (exposure_s + 60.0)))
    consecutive_failures = 0

    try:
        for i in range(n_frames):
            if _cancelled():
                logger.info("Live stacking cancelled after %d frames", stacker.frames_stacked)
                break
            if not is_science_capture and not _preview_commands_allowed():
                logger.warning(
                    "Live stacking: science capture became active — stopping "
                    "preview frames (issue #116)"
                )
                with _stack_lock:
                    _stack_state["error"] = (
                        "stopped: science capture active (issue #116)"
                    )
                break
            if not _stack_hold_for_link(_cancelled, is_science_capture):
                if _cancelled():
                    logger.info("Live stacking cancelled while waiting for the link")
                    break
                msg = (f"stopped: no contact with the "
                       f"{', '.join(sorted(_link_lost)) or 'telescope'} for "
                       f"{_STACK_LINK_WAIT_S:.0f} s; no frame {i + 1} "
                       f"captured (issue #266)")
                logger.error("Live stacking: %s", msg)
                with _stack_lock:
                    _stack_state["error"] = msg
                    _stack_state["last_reason"] = msg
                break
            if not _acquire_device_for_stack(_cancelled, device_wait_s):
                if _cancelled():
                    logger.info("Live stacking cancelled while waiting for the camera")
                    break
                holder = _stack_device_holder() or "another operation"
                msg = (f"stopped: camera stayed busy ({holder}) for "
                       f"{device_wait_s:.0f} s; no frame {i + 1} captured "
                       f"(issue #294)")
                logger.error("Live stacking: %s", msg)
                with _stack_lock:
                    _stack_state["error"] = msg
                    _stack_state["last_reason"] = msg
                break
            left = None
            try:
                try:
                    # Under the lock, any filter move has finished.
                    if stacker.filter_name is None:
                        stacker.filter_name = _selected_filter_name()
                    if not ref_read:
                        # Fix the reference before any frame is accepted; a
                        # stack that cannot read where the mount is does not
                        # start, as it could never notice the mount leaving.
                        for attempt in range(_STACK_ANCHOR_READS):
                            ref_ra_h, ref_dec = _read_mount_radec()
                            if ref_ra_h is not None and ref_dec is not None:
                                break
                            if _tel is None:
                                break
                            if attempt + 1 < _STACK_ANCHOR_READS:
                                time.sleep(0.5)
                        if _tel is not None and (ref_ra_h is None or ref_dec is None):
                            left = ("the mount's position could not be read "
                                    "to fix the stack's field")
                        else:
                            ref_read = True
                        if (ref_read and stacker.sky_ra_h is None
                                and not field_unverified and ref_ra_h is not None):
                            # No commanded goto to name the field: the
                            # mount's own reading is the best record of it.
                            stacker.sky_ra_h, stacker.sky_dec = ref_ra_h, ref_dec
                            with _stack_lock:
                                _stack_state["field_ra_h"] = ref_ra_h
                                _stack_state["field_dec"] = ref_dec
                    if left is None:
                        left = _stack_left_target(start_goto, ref_ra_h, ref_dec,
                                                  nudge_settled)
                    if left is None:
                        _cam.expose(exposure_s, readout_timeout=60.0,
                                    cancel_check=_cancelled)
                        img = _cam.image_array()
                        # A frame exposed while the mount moved away is not
                        # of this field: drop it rather than stack it.
                        left = _stack_left_target(start_goto, ref_ra_h, ref_dec,
                                                  nudge_settled)
                finally:
                    _device_lock.release()
            except ExposureCancelled:
                logger.info("Live stacking: exposure cancelled")
                break
            except Exception as exc:
                logger.error("Live stacking: frame %d capture failed: %s", i + 1, exc)
                # A frame lost to a dropped link is the link's fault, not the
                # camera's: the next pass waits for the link instead (#266).
                if not _link_lost:
                    consecutive_failures += 1
                reason = f"frame {i + 1} capture failed: {exc}"[:300]
                with _stack_lock:
                    _stack_state["frames_failed"] = int(
                        _stack_state.get("frames_failed") or 0) + 1
                    _stack_state["last_error"] = reason
                    _stack_state["last_reason"] = reason
                # The unattended imaging handoff owns this worker and does not
                # watch for it ending, so keep retrying there: a camera that
                # recovers should still get the rest of the night's frames.
                if (not is_science_capture and consecutive_failures
                        >= _STACK_MAX_CONSECUTIVE_CAPTURE_FAILURES):
                    msg = (f"stopped: {consecutive_failures} frames in a row "
                           f"failed to capture; last: {exc}")[:300]
                    logger.error("Live stacking: %s", msg)
                    with _stack_lock:
                        _stack_state["error"] = msg
                    break
                continue
            consecutive_failures = 0
            if left is not None:
                if ref_read:
                    msg = (f"stopped: mount left "
                           f"{target_name or 'the stack field'} — {left}; "
                           f"frame {i + 1} not stacked (issue #260)")[:300]
                else:
                    msg = (f"stopped before the first frame — {left} "
                           f"(issue #260)")[:300]
                logger.error("Live stacking: %s", msg)
                with _stack_lock:
                    _stack_state["error"] = msg
                    _stack_state["last_reason"] = msg
                    _stack_state["left_target"] = left
                break

            import numpy as np
            from src.telescope_specs import (
                bayer_luminance, camera_number, is_bayer_camera)
            if is_bayer_camera(_cam) and np.ndim(img) == 2:
                # Align and co-add luminance: shifting a mosaic mixes colours.
                img = bayer_luminance(img, camera_number(_cam, "maxadu"))
            info = stacker.add_frame(img)
            logger.info("Live stacking: frame %d/%d — %s (stacked=%d offset=%s)",
                        i + 1, n_frames, info["reason"], info["frames_stacked"],
                        info["offset"])

            # Refresh the preview periodically (and on the final frame).
            if stacker.frames_stacked and (
                stacker.frames_stacked % max(1, preview_every) == 0 or i == n_frames - 1
            ):
                try:
                    png = stacker.preview_png_b64()
                except Exception as exc:
                    png = None
                    logger.warning("Live stacking: preview render failed: %s", exc)
                with _stack_lock:
                    if png:
                        _stack_preview_b64 = png

            with _stack_lock:
                _stack_state.update({
                    "frames_stacked":  stacker.frames_stacked,
                    "frames_total":    stacker.frames_total,
                    "frames_rejected": stacker.frames_rejected,
                    "last_offset":     list(info["offset"]),
                    "snr_gain":        round(stacker.snr_gain(), 2),
                    "last_reason":     info.get("reason"),
                })

        # Final preview render so the UI always ends on the best image.
        if stacker.frames_stacked:
            try:
                png = stacker.preview_png_b64()
                if png:
                    with _stack_lock:
                        _stack_preview_b64 = png
            except Exception:
                pass

        export_path = None
        if export_science and stacker.frames_stacked:
            try:
                export_path = _export_live_stack_science(
                    stacker, target_name=target_name,
                    enqueue=enqueue_photometry,
                )
            except Exception as exp_exc:
                logger.error("Live stack science export failed: %s", exp_exc)
                with _stack_lock:
                    _stack_state["error"] = f"stack export failed: {exp_exc}"[:300]

        with _stack_lock:
            _stack_state["running"]  = False
            _stack_state["finished"] = True
            _stack_state["status"]   = "finished"
            _stack_state["waiting_on"] = None
            if export_path:
                _stack_state["export_path"] = export_path
        logger.info("Live stacking complete — %d frames stacked (SNR gain ~%.1f×)%s",
                    stacker.frames_stacked, stacker.snr_gain(),
                    f" export={export_path}" if export_path else "")
    except Exception as exc:
        with _stack_lock:
            _stack_state["error"]   = str(exc)
            _stack_state["running"] = False
            _stack_state["status"]  = "failed"
            _stack_state["waiting_on"] = None
        logger.error("Live stacking crashed: %s", exc)


def _count_stars_in_array(image_array) -> int:
    """Return a source count from a raw image array (nested list or ndarray)."""
    try:
        import numpy as np
        from photutils.detection import DAOStarFinder
        from astropy.stats import sigma_clipped_stats

        data = np.array(image_array, dtype=np.float64)
        if data.ndim == 3:          # colour / 3-axis ALPACA response → take first plane
            data = data[0]
        _, median, std = sigma_clipped_stats(data, sigma=3.0)
        if std <= 0:
            return 0
        finder = DAOStarFinder(fwhm=4.0, threshold=5.0 * std, exclude_border=True)
        sources = finder(data - median)
        return len(sources) if sources is not None else 0
    except Exception as exc:
        logger.debug("_count_stars_in_array error: %s", exc)
        # Crude fallback: count pixels > 8σ above mean
        try:
            import numpy as np
            data = np.array(image_array, dtype=np.float64)
            if data.ndim == 3:
                data = data[0]
            m, s = float(data.mean()), float(data.std())
            return int((data > m + 8 * s).sum()) if s > 0 else 0
        except Exception:
            return 0


def _wait_slew_complete(timeout: float = 120.0) -> bool:
    """Block until the telescope stops slewing.

    Returns True if the mount reported Slewing=False before the timeout,
    False if it timed out (caller should treat the pointing as unreliable).
    """
    # Brief window for the async command to be accepted and slewing to begin
    start = time.monotonic()
    while time.monotonic() - start < 6:
        if _sched_cancelled():
            return False
        try:
            if _tel and _tel.is_slewing():
                break
        except Exception:
            pass
        time.sleep(0.25)
    # Now wait for it to finish. A mount stuck reporting Slewing=True must
    # not make the schedule unabortable: without the cancel check, an abort
    # request sat ignored for the full timeout while the thread spun here.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _sched_cancelled():
            logger.info("Slew wait abandoned: schedule cancelled")
            return False
        try:
            if _tel and not _tel.is_slewing():
                return True
        except Exception:
            pass
        time.sleep(0.5)
    logger.warning("Slew did not complete within %.0f s", timeout)
    return False


def _is_below_horizon_device_error(exc: BaseException) -> bool:
    """True when Seestar/ALPACA refused a slew/track because the target is down.

    ErrorNumber 1279 is ALPACA's generic driver-exception code (0x4ff), not a
    horizon-specific status. Only treat the failure as an intentional skip when
    the message identifies a horizon refusal (issue #68) — bare 1279 may be an
    unrelated mount/firmware fault and must still cancel/fail the item.
    """
    msg = str(exc).lower()
    return "below horizon" in msg


def _observer_lat_lon_from_disk() -> tuple:
    """Read configured observer lat/lon without IP-geolocation enrichment.

    `_load_config()` always runs `enrich_config_with_location()`, which can block
    up to 5s on ip-api.com when lat/lon are unset. `_slew_rejection` is called
    per candidate (e.g. reachable-target scans), so enrichment here would stall
    an offline node for minutes. Only explicit config.yaml values count.
    """
    try:
        with open("config.yaml") as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    obs = (cfg.get("safety") or {}).get("observer") or {}
    o2 = cfg.get("observatory") or {}
    try:
        lat = float(obs.get("latitude") or o2.get("latitude") or 0.0 or 0.0)
        lon = float(obs.get("longitude") or o2.get("longitude") or 0.0 or 0.0)
    except (TypeError, ValueError):
        return 0.0, 0.0
    return lat, lon


def _observer_site_from_disk() -> tuple:
    """(lat, lon east-positive, elevation_m or None) from config.yaml.

    Same keys and precedence as :func:`_observer_lat_lon_from_disk`
    (``safety.observer`` then ``observatory``); elevation comes from
    ``safety.observer.elevation`` or ``observatory.elevation``. No
    IP-geolocation enrichment -- this runs on connect/slew paths.
    """
    lat, lon = _observer_lat_lon_from_disk()
    elev = None
    try:
        with open("config.yaml") as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        cfg = {}
    if isinstance(cfg, dict):
        obs = (cfg.get("safety") or {}).get("observer") or {}
        o2 = cfg.get("observatory") or {}
        raw = obs.get("elevation")
        if raw in (None, ""):
            raw = o2.get("elevation")
        if raw not in (None, ""):
            try:
                elev = float(raw)
            except (TypeError, ValueError):
                elev = None
    return lat, lon, elev


def _public_site_time(raw: Any) -> Optional[dict]:
    """Whitelist a site/time reading for API/status output.

    Device/transport exception text stays in the node log; responses carry
    only which properties failed (CodeQL: no exception text to clients).
    """
    if not isinstance(raw, dict):
        return None

    def _num(v: Any) -> Optional[float]:
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    utc = raw.get("utcdate")
    out: dict = {
        "utcdate": utc if isinstance(utc, str) else None,
        "sitelatitude": _num(raw.get("sitelatitude")),
        "sitelongitude": _num(raw.get("sitelongitude")),
        "siteelevation": _num(raw.get("siteelevation")),
        "node_utc": raw.get("node_utc") if isinstance(raw.get("node_utc"), str) else None,
        "clock_offset_s": _num(raw.get("clock_offset_s")),
        "read_failed": sorted(str(k) for k in (raw.get("errors") or {})),
    }
    if "sent" in raw or "put_errors" in raw:
        sent = raw.get("sent") or {}
        out["sent"] = {str(k): (v if isinstance(v, str) else _num(v))
                       for k, v in sent.items()}
        out["put_failed"] = sorted(str(k) for k in (raw.get("put_errors") or {}))
        out["ok"] = bool(raw.get("ok"))
        if isinstance(raw.get("clock_corrected"), bool):
            out["clock_corrected"] = raw["clock_corrected"]
        if raw.get("clock_sync_method") == "seestar_native":
            out["clock_sync_method"] = "seestar_native"
        if isinstance(raw.get("warning"), str):
            out["warning"] = raw["warning"]
        if raw.get("skipped"):
            out["skipped"] = str(raw["skipped"])
    for key in ("reason", "synced_at"):
        if isinstance(raw.get(key), str):
            out[key] = raw[key]
    return out


def _sync_mount_site_time(reason: str) -> Optional[dict]:
    """Best-effort: push configured site + node UTC to the mount (issue #149).

    The Seestar computes its own alt-az tracking rate from its clock and
    site, which normally come from the phone app and are lost when it is
    power-cycled (e.g. by the SwitchBot). With a wrong clock it keeps
    reporting ``tracking: true`` while stars trail. Never raises; the result
    (including read-back and clock offset) is stored under
    ``_state["telescope"]["site_time"]`` for /api/status.
    """
    tel = _tel
    if tel is None or not hasattr(tel, "sync_site_and_time"):
        return None
    lat, lon, elev = _observer_site_from_disk()
    if lat == 0.0 and lon == 0.0:
        logger.warning("Mount site/time sync (%s) skipped: observer lat/lon not "
                       "configured", reason)
        return None
    if reason != "manual":
        # Issue #338: do not rewrite a clock/site that is already correct. The
        # Seestar's ALPACA UTCDate setter can knock its clock ~12 h off; every
        # tracking/slew/connect sync used to repeat that write and break a
        # healthy clock until a native sync repaired it. Read first; only push
        # when the device is wrong or cannot be read.
        try:
            with _device_lock:
                current = tel.read_site_and_time()
        except Exception as exc:  # noqa: BLE001 - unknown means sync
            logger.debug("Mount site/time pre-check (%s) failed: %s", reason, exc)
            current = None
        if isinstance(current, dict):
            offset = current.get("clock_offset_s")
            site_lat = current.get("sitelatitude")
            site_lon = current.get("sitelongitude")
            clock_ok = (isinstance(offset, (int, float))
                        and abs(offset) <= CLOCK_TOLERANCE_S)
            site_ok = (isinstance(site_lat, (int, float))
                       and isinstance(site_lon, (int, float))
                       and abs(float(site_lat) - lat) <= 0.01
                       and abs(float(site_lon) - lon) <= 0.01)
            if clock_ok and site_ok:
                result = dict(current)
                result["sent"] = {}
                result["put_errors"] = {}
                result["ok"] = True
                result["clock_corrected"] = True
                result["skipped"] = "already_correct"
                result["reason"] = reason
                result["synced_at"] = datetime.now(timezone.utc).isoformat()
                result = _public_site_time(result)
                with _state_lock:
                    _state["telescope"]["site_time"] = copy.deepcopy(result)
                logger.info("Mount site/time sync (%s) skipped: clock %+.3f s "
                            "and site already correct", reason, float(offset))
                return result
    try:
        with _device_lock:
            if reason == "manual":
                result = tel.sync_site_and_time(lat, lon, elev, manual=True)
            else:
                result = tel.sync_site_and_time(lat, lon, elev)
    except Exception as exc:  # noqa: BLE001 - must never block the caller
        logger.warning("Mount site/time sync (%s) failed: %s", reason, exc)
        return None
    if not isinstance(result, dict):
        return None
    for attr, msg in sorted((result.get("put_errors") or {}).items()):
        logger.info("Mount site/time sync (%s): %s not applied: %s", reason, attr, msg)
    result = dict(result)
    result["reason"] = reason
    result["synced_at"] = datetime.now(timezone.utc).isoformat()
    result = _public_site_time(result)
    if result.get("clock_corrected") is False:
        _telemetry.event("mount_clock_not_corrected", severity="warning",
                         detail={"reason": reason,
                                 "clock_offset_s": result.get("clock_offset_s")})
    with _state_lock:
        _state["telescope"]["site_time"] = copy.deepcopy(result)
    return result


def _slew_rejection(ra_h: float, dec_d: float) -> Optional[str]:
    """Return a human-readable reason a RA/Dec slew should be refused, or None.

    Gates on the SafetyManager's overall safe state and on geometric altitude /
    the configured horizon mask.  Used by both the manual slew route and the
    scheduler so the two paths enforce identical safety rules.

    An empty horizon mask used to skip the altitude check entirely, so a lead
    item below the geometric horizon reached the Seestar, raised Error 1279, and
    cancelled the night at 1/N (issue #68). Always refuse alt < floor when the
    observer location is known.
    """
    if _safety_mgr is not None and not _safety_mgr.is_safe():
        reason = _safety_mgr.status().get("reason") or "unknown"
        return f"system is in an unsafe state ({reason})"

    lat, lon = _observer_lat_lon_from_disk()
    if lat == 0.0 and lon == 0.0:
        return None
    try:
        from astropy.coordinates import AltAz, EarthLocation, SkyCoord
        from astropy.time import Time
        import astropy.units as u
        loc = EarthLocation(lat=lat * u.deg, lon=lon * u.deg)
        frame = AltAz(obstime=Time.now(), location=loc)
        coord = SkyCoord(ra=ra_h * 15.0 * u.deg, dec=dec_d * u.deg).transform_to(frame)
        alt, az = float(coord.alt.deg), float(coord.az.deg)
    except Exception as exc:
        logger.debug("Altitude RA/Dec check skipped: %s", exc)
        return None

    # Geometric floor even with an empty mask — Seestar Error 1279 otherwise.
    min_alt = 0.0
    if _safety_mgr is not None:
        try:
            min_alt = float(_safety_mgr.min_safe_altitude(az))
        except Exception:
            min_alt = 0.0
    if alt < min_alt:
        label = "horizon mask" if (_safety_mgr is not None
                                   and getattr(_safety_mgr, "_horizon_mask", None)
                                   ) else "below horizon"
        return (f"{label}: Alt {alt:.1f}° is below the "
                f"{min_alt:.1f}° limit at Az {az:.1f}°")
    return None


def _scan_slew_to(alt: float, az: float) -> None:
    """
    Slew to an Alt/Az position for the horizon scan.
    Tries native Alt/Az first; falls back to RA/Dec conversion via astropy.
    Blocks until the slew completes.
    """
    try:
        with _device_lock:
            _mark_pending_goto("horizon_scan")
            _tel.begin_slew_altaz(alt, az)
        _wait_slew_complete()
        return
    except Exception as exc:
        logger.debug("Alt/Az slew failed (%s) — trying RA/Dec fallback", exc)

    # RA/Dec fallback
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord
    from astropy.time import Time
    import astropy.units as u
    cfg = _load_config()
    obs = cfg.get("safety", {}).get("observer", {})
    lat = float(obs.get("latitude", 0.0))
    lon = float(obs.get("longitude", 0.0))
    loc   = EarthLocation(lat=lat * u.deg, lon=lon * u.deg)
    frame = AltAz(obstime=Time.now(), location=loc)
    coord = SkyCoord(alt=alt * u.deg, az=az * u.deg, frame=frame)
    eq    = coord.icrs
    with _device_lock:
        _mark_pending_goto("horizon_scan")
        _tel.slew_to_coordinates(float(eq.ra.deg) / 15.0, float(eq.dec.deg))


def _run_horizon_scan(
    floor_alt: float,
    start_alt: float,
    step_deg:  float,
    exposure_s: float,
    star_threshold: int,
    settle_s: float,
) -> None:
    """Background thread: slew to 12 azimuths × N altitudes, count stars, build mask.

    Cloud detection: structural obstructions (trees, buildings) only block low
    altitudes.  If the topmost test position for a spoke already shows zero stars,
    that reading is a cloud suspect rather than a true horizon.  When >67% of
    completed spokes are cloud-suspected the scan aborts early; >40% sets a
    warning flag so the user knows to treat the result with caution.
    """
    import numpy as np

    N       = 12
    AZ_STEP = 30

    # Fraction thresholds for cloud detection (fraction of completed directions)
    CLOUD_WARN_FRAC  = 0.40   # warn when this fraction of spokes suspect clouds
    CLOUD_ABORT_FRAC = 0.67   # abort when this fraction of spokes suspect clouds

    directions = [
        {"az": i * AZ_STEP, "status": "pending", "horizon_alt": None,
         "steps": [], "cloud_suspect": False}
        for i in range(N)
    ]
    with _scan_lock:
        _scan_state.update({
            "running":       True,
            "cancelled":     False,
            "directions":    directions,
            "result":        None,
            "error":         None,
            "cloud_warning": False,
            "cloud_abort":   False,
            "cloud_dirs":    0,
        })

    result_alts: list[float] = []
    cloud_dir_count = 0   # directions whose top altitude had < star_threshold stars

    try:
        for i in range(N):
            az = i * AZ_STEP

            with _scan_lock:
                if _scan_state["cancelled"]:
                    _scan_state["running"] = False
                    return
                _scan_state["directions"][i]["status"] = "scanning"

            altitudes = list(np.arange(start_alt, floor_alt - 1e-6, -step_deg))
            if not altitudes or altitudes[-1] > floor_alt + 1e-6:
                altitudes.append(floor_alt)

            last_clear_alt: Optional[float] = None
            top_alt_stars: Optional[int]    = None   # stars at highest tested altitude

            for alt_idx, alt in enumerate(altitudes):
                with _scan_lock:
                    if _scan_state["cancelled"]:
                        _scan_state["running"] = False
                        return

                # ── slew ──────────────────────────────────────────────────────
                try:
                    _scan_slew_to(alt, az)
                except Exception as exc:
                    logger.error("Scan: slew to Alt=%.1f Az=%.1f failed: %s", alt, az, exc)
                    with _scan_lock:
                        _scan_state["directions"][i]["steps"].append(
                            {"alt": alt, "stars": None, "error": str(exc)}
                        )
                    continue

                time.sleep(settle_s)   # vibration settle

                # ── expose + count ────────────────────────────────────────────
                stars: Optional[int] = None
                try:
                    with _device_lock:
                        _cam.expose(exposure_s, readout_timeout=60.0)
                        img = _cam.image_array()
                    stars = _count_stars_in_array(img)
                    logger.info("Scan: Alt=%.1f Az=%.1f → %d stars", alt, az, stars)
                except Exception as exc:
                    logger.error("Scan: exposure at Alt=%.1f Az=%.1f failed: %s", alt, az, exc)

                # Record star count at the highest tested altitude for this spoke
                if alt_idx == 0 and stars is not None:
                    top_alt_stars = stars

                with _scan_lock:
                    _scan_state["directions"][i]["steps"].append(
                        {"alt": alt, "stars": stars}
                    )

                if stars is not None and stars >= star_threshold:
                    last_clear_alt = alt
                elif last_clear_alt is not None:
                    # Transition found: had sky, now blocked → stop descending.
                    # This is the real horizon for this azimuth — don't keep going.
                    break

            # ── Cloud detection for this direction ────────────────────────────
            # A structural obstruction only blocks low altitude.  If the top
            # altitude already had zero stars AND we never found clear sky, that's
            # a cloud signal, not a permanent obstruction.
            cloud_suspect = (
                top_alt_stars is not None
                and top_alt_stars < star_threshold
                and last_clear_alt is None
            )
            if cloud_suspect:
                cloud_dir_count += 1
                logger.warning(
                    "Scan: Az=%.0f° — 0 stars at %.1f° (cloud cover suspected, not obstruction)",
                    az, start_alt,
                )

            with _scan_lock:
                _scan_state["directions"][i]["cloud_suspect"] = cloud_suspect
                _scan_state["cloud_dirs"] = cloud_dir_count

            # ── Rolling cloud-abort check (after ≥3 directions) ──────────────
            dirs_done = i + 1
            if dirs_done >= 3:
                cloud_frac = cloud_dir_count / dirs_done
                if cloud_frac > CLOUD_ABORT_FRAC:
                    logger.error(
                        "Scan: aborting — %d/%d directions show no stars at %.1f° "
                        "(widespread cloud cover suspected)",
                        cloud_dir_count, dirs_done, start_alt,
                    )
                    with _scan_lock:
                        _scan_state["cloud_warning"] = True
                        _scan_state["cloud_abort"]   = True
                        _scan_state["error"] = (
                            f"{cloud_dir_count}/{dirs_done} directions showed no stars at "
                            f"{start_alt:.0f}° — clouds suspected. "
                            "Wait for a clear night and try again."
                        )
                        _scan_state["running"] = False
                    return
                elif cloud_frac > CLOUD_WARN_FRAC:
                    with _scan_lock:
                        _scan_state["cloud_warning"] = True

            # ── Derive horizon altitude for this azimuth ──────────────────────
            if last_clear_alt is None:
                # Never saw sky — could be full obstruction OR cloud.
                # Store start_alt as a conservative limit; the cloud_suspect flag
                # tells the UI not to trust this reading.
                horizon_alt = round(start_alt, 1)
            elif last_clear_alt <= floor_alt + 1e-6:
                # Still clear at the hardware floor — real horizon is below our range
                horizon_alt = 0.0
            else:
                horizon_alt = round(last_clear_alt, 1)

            result_alts.append(horizon_alt)
            with _scan_lock:
                _scan_state["directions"][i]["status"]      = "done"
                _scan_state["directions"][i]["horizon_alt"] = horizon_alt

        # Final cloud-warning pass over all completed directions
        if cloud_dir_count / N > CLOUD_WARN_FRAC:
            with _scan_lock:
                _scan_state["cloud_warning"] = True

        result = [[result_alts[i], i * AZ_STEP] for i in range(N)]
        with _scan_lock:
            _scan_state["result"]  = result
            _scan_state["running"] = False
        logger.info("Horizon scan complete: %s", result)

    except Exception as exc:
        logger.error("Horizon scan crashed: %s", exc)
        with _scan_lock:
            _scan_state["error"]   = str(exc)
            _scan_state["running"] = False


def _on_cloud_location(lat: float, lon: float, session: bool = False) -> None:
    """Cloud told us the node's current effective observer location (a
    portable node's active session site, or its fixed coordinates). The
    node agent has no other way to learn this -- it only knows whatever
    static lat/lon is in its own config.yaml otherwise, which is exactly
    what left a just-moved portable node's own safety/dawn calculations
    silently wrong until a manual fix.

    If the location actually changed: update local config + the live
    safety manager to match, and kick off a horizon re-scan in the
    background. Deliberately no manual control here -- a portable node's
    obstructions are different at every site, so this should just happen
    rather than requiring the member to notice and trigger it themselves.
    """
    try:
        cfg = _load_config()
        if "safety" not in cfg or cfg["safety"] is None:
            cfg["safety"] = {}
        obs_cfg = cfg.get("observatory") or {}
        manual = obs_cfg.get("manual_site")
        if manual and not session:
            # The owner's explicit site outranks the registered one, including
            # when a session elsewhere has just ended.
            lat, lon = float(manual["latitude"]), float(manual["longitude"])
        observer = cfg["safety"].get("observer") or {}
        old_lat, old_lon = observer.get("latitude"), observer.get("longitude")
        moved = (
            old_lat is None or old_lon is None
            or abs(float(old_lat) - lat) > 0.01
            or abs(float(old_lon) - lon) > 0.01
        )
        cfg["safety"]["observer"] = {**observer, "latitude": lat, "longitude": lon}
        if session:
            cfg["observatory"] = {**obs_cfg, "site_source": "cloud_session"}
        elif manual:
            cfg["observatory"] = {**obs_cfg, "latitude": lat, "longitude": lon,
                                  "site_source": "manual"}
        elif moved or obs_cfg.get("site_source") == "cloud_session":
            # Both sections: observatory wins on the next load, and may still
            # hold the session site mirrored into it.
            cfg["observatory"] = {**obs_cfg, "latitude": lat, "longitude": lon,
                                  "site_source": "cloud"}
        atomic_write_text("config.yaml", yaml.dump(
            cfg, default_flow_style=False, sort_keys=False, allow_unicode=True))
        if _safety_mgr is not None:
            _safety_mgr.set_observer(lat, lon)
    except Exception as exc:
        logger.warning("Could not update local observer location: %s", exc)
        return

    if not moved:
        return
    logger.info(
        "Observer location changed to (%.4f, %.4f) — starting horizon scan", lat, lon)
    with _scan_lock:
        if _scan_state["running"]:
            logger.info("Horizon scan already running — skipping")
            return
    threading.Thread(
        target=_auto_horizon_scan, daemon=True, name="auto-horizon-scan"
    ).start()


def _on_cloud_dry_run(enabled: bool) -> None:
    """Cloud told us this node's admin dry-run testing mode changed (see
    cloud/registry.py::dry_run_active). While enabled the safety watchdog
    ignores actual sun position, so a full night run — real slews, real
    exposures — can be exercised in daylight. Applied only to the live
    manager; not persisted to config.yaml since it's a bounded, cloud-owned
    testing window rather than a standing local setting."""
    if _safety_mgr is not None:
        _safety_mgr.set_dry_run(enabled)


# ── Tonight's intent ───────────────────────────────────────────────────────────
#
# The cloud decides each night whether this telescope observes: the member
# accepted, declined, said nothing (and the recommendation runs), stood the node
# down, or the weather closed it. See cloud/nightly.py. The node holds the last
# answer so it keeps behaving sensibly when the cloud is unreachable.

_tonight_lock = threading.Lock()
_tonight: dict = {}

# Local hard stand-down latch (issue #135). Cloud tonight intent can flap or
# arrive late; auto_run_plans=false alone previously left schedule/imaging/
# companion paths able to slew. This latch stays set until explicit re-arm.
_stand_down_latch = False
_stand_down_latch_reason = ""
# Who armed it (issue #258): "local" (POST /api/standdown) or "tonight"
# (the cloud's tonight intent), so a refusal can say so.
_stand_down_latch_source = ""
_stand_down_latch_lock = threading.Lock()

#: Tonight statuses that mean "nobody has decided yet", not "stop". The cloud
#: reports them as observing=false ("Awaiting a decision; the recommendation
#: will run automatically if nobody answers."), which used to arm the latch
#: and refuse the owner's own MCP slews (issue #258). Unattended plans stay
#: held by the intent itself; directed work is not blocked.
_TONIGHT_PENDING_STATUSES = frozenset({"proposed"})


def _set_stand_down_latch(reason: str = "", source: str = "local") -> None:
    """Arm the local stand-down latch — blocks auto slews/exposes/schedules."""
    global _stand_down_latch, _stand_down_latch_reason, _stand_down_latch_source
    with _stand_down_latch_lock:
        _stand_down_latch = True
        _stand_down_latch_reason = (reason or "stand-down")[:300]
        _stand_down_latch_source = source or "local"
    logger.warning("Stand-down latch ARMED by %s (%s) — auto imaging blocked "
                   "until re-arm (issue #135)", _stand_down_latch_source,
                   _stand_down_latch_reason)


def _clear_stand_down_latch(reason: str = "re-arm") -> None:
    """Clear the local stand-down latch (tonight accept / explicit re-arm)."""
    global _stand_down_latch, _stand_down_latch_reason, _stand_down_latch_source
    with _stand_down_latch_lock:
        was = _stand_down_latch
        _stand_down_latch = False
        _stand_down_latch_reason = ""
        _stand_down_latch_source = ""
    if was:
        logger.info("Stand-down latch CLEARED (%s)", reason)


def _stand_down_latch_detail() -> str:
    """Who armed the latch and why, for refusal messages (issue #258)."""
    with _stand_down_latch_lock:
        reason = _stand_down_latch_reason or "latch"
        source = _stand_down_latch_source
    if source == "tonight":
        who = "armed by tonight's intent from the cloud"
    elif source == "local":
        who = "armed by a stand-down on this node"
    else:
        who = "armed"
    return (f"{who}: {reason}. Clear it with node_rearm (directed work only) "
            "or by accepting tonight")


def _stand_down_latched() -> bool:
    with _stand_down_latch_lock:
        return bool(_stand_down_latch)


def _on_cloud_tonight(intent: dict) -> None:
    """Tonight's intent changed. Act on it immediately.

    Called only on a change, so cancelling here does not fight the scheduler on
    every poll. A member standing their telescope down is an instruction: the
    running schedule is cancelled and the mount parked, rather than allowed to
    finish the current target first.
    """
    with _tonight_lock:
        previous = dict(_tonight)
        _tonight.clear()
        _tonight.update(intent or {})

    if intent.get("observing"):
        _clear_stand_down_latch(reason=f"tonight observing ({intent.get('status', '')})")
        # Only a member's fresh accept is an explicit go that ends an abort
        # hold (issue #259). The auto-accept at the respond-by deadline and
        # the weather hold lifting are automatic and must not undo an abort.
        fresh_member_accept = (
            intent.get("decided_via") == "member"
            and previous.get("status") != "weather_hold"
            and not (previous.get("observing")
                     and previous.get("decided_via") == "member"))
        if fresh_member_accept:
            _clear_sched_abort_latch(f"tonight accepted ({intent.get('status', '')})")
        logger.info("Tonight: observing (%s)", intent.get("status", ""))
        return

    reason = intent.get("reason") or intent.get("status") or "no reason given"
    if str(intent.get("status") or "").strip().lower() in _TONIGHT_PENDING_STATUSES:
        # A pending decision is not a stand-down (issue #258): unattended
        # plans wait on the intent, but nothing is cancelled or parked and the
        # owner can still drive the scope.
        logger.info("Tonight: awaiting a decision — unattended plans wait (%s)",
                    reason)
        _telemetry.event("tonight_awaiting_decision", severity="info",
                         detail={"status": intent.get("status", ""),
                                 "reason": str(reason)[:200]})
        return
    _set_stand_down_latch(reason, source="tonight")
    logger.warning("Tonight: not observing — %s", reason)

    with _sched_lock:
        was_running = _sched_state["running"]
        if was_running:
            _sched_state["cancelled"] = True
    with _imaging_lock:
        was_imaging = bool(_imaging_state.get("running"))

    _telemetry.event("tonight_stand_down",
                     severity="info",
                     detail={"status": intent.get("status", ""),
                             "reason": str(reason)[:200],
                             "schedule_was_running": was_running,
                             "imaging_was_running": was_imaging})

    if was_imaging:
        # The unattended imaging handoff (_run_imaging_block) polls
        # _tonight_allows_observing() only every 5s, and even then only
        # stops taking new frames -- it does not itself abort or park.
        # Tell its background stacking thread to stop right away rather
        # than waiting out that window with the mount still exposing.
        with _stack_lock:
            _stack_state["cancelled"] = True

    if was_running or was_imaging:
        # Stop the exposure in progress rather than waiting for it to finish;
        # a stand-down usually means something is wrong with the telescope.
        try:
            if _cam is not None:
                _cam.abort_exposure()
        except Exception as exc:
            logger.debug("Abort on stand-down failed: %s", exc)
        try:
            if _tel is not None:
                with _device_lock:
                    _tel.park()
                logger.info("Parked on stand-down")
        except Exception as exc:
            logger.debug("Park on stand-down failed: %s", exc)


def _tonight_intent() -> dict:
    with _tonight_lock:
        return dict(_tonight)


def _tonight_allows_observing() -> bool:
    """Whether tonight's intent permits observing right now.

    Defaults to True before the cloud has answered: a node that has never heard
    otherwise behaves as it always has, and the SafetyManager still decides
    whether it is actually safe to open.

    Issue #135: a local stand-down latch always wins, even if cloud intent is
    empty or still says observing, until explicit re-arm / tonight accept.
    """
    if _stand_down_latched():
        return False
    intent = _tonight_intent()
    if not intent:
        return True
    return bool(intent.get("observing"))


#: Object types worth looking at, in the order we would rather image them.
#: These are pyongc's full type names, as they appear in _dso_catalog -- the
#: abbreviations you might expect ("PN", "GCl") do not occur.
#:
#: Deliberately not ordered by brightness: someone who asked for an imaging
#: programme wants something that reads as a picture. A nebula or a globular
#: does that; the 9,793 mostly-anonymous galaxies in the catalogue do not,
#: which is why Galaxy sits near the end rather than dominating by count.
_IMAGING_TYPES = (
    "Emission Nebula",
    "Reflection Nebula",
    "Planetary Nebula",
    "Star cluster + Nebula",
    "Supernova remnant",
    "HII Ionized region",
    "Nebula",
    "Globular Cluster",
    "Open Cluster",
    "Galaxy",
    "Galaxy Pair",
    "Galaxy Triplet",
    "Group of galaxies",
)

#: Objects with a Messier number first, then NGC. A member recognises M51.
def _imaging_rank(obj: dict) -> tuple:
    obj_id = str(obj.get("id") or "")
    named = 0 if obj_id.startswith("M") and obj_id[1:].isdigit() else 1
    try:
        type_rank = _IMAGING_TYPES.index(str(obj.get("type") or ""))
    except ValueError:
        type_rank = len(_IMAGING_TYPES)
    return (named, type_rank, obj_id)


def _pick_imaging_target() -> Optional[dict]:
    """A catalogue object worth imaging that is safely reachable right now.

    Reuses _slew_rejection so the imaging half of the night obeys exactly the
    same horizon mask and safety state as the research half -- an unattended
    slew must not be able to reach somewhere a scheduled one could not.
    """
    candidates = [o for o in _dso_catalog
                  if str(o.get("type") or "") in _IMAGING_TYPES]
    for obj in sorted(candidates, key=_imaging_rank):
        try:
            if _slew_rejection(float(obj["ra"]), float(obj["dec"])) is None:
                return obj
        except (TypeError, ValueError, KeyError):
            continue
    return None


def _run_imaging_block(target: Optional[dict] = None) -> None:
    """Point at something and build a stacked image until the night ends.

    Runs when a bounded research block finishes and the member asked for
    imaging afterwards. Nobody is awake for this, so it is deliberately
    unambitious: pick one target, centre it, stack, and stop the moment safety
    says so. It never re-slews looking for something better -- a mount hunting
    around an empty sky at 3am is worse than a shorter stack.
    """
    if target is None:
        target = _pick_imaging_target()
    if target is None:
        logger.info("Imaging: nothing reachable right now — skipping")
        _telemetry.event("imaging_no_target", severity="info", detail={})
        return

    name = str(target.get("id") or "?")
    ra, dec = float(target["ra"]), float(target["dec"])

    reason = _slew_rejection(ra, dec)
    if reason:
        logger.info("Imaging: %s not reachable (%s)", name, reason)
        return

    logger.info("Imaging: starting on %s", name)
    _telemetry.event("imaging_started", severity="info",
                     detail={"target": name, "ra": ra, "dec": dec})
    with _imaging_lock:
        _imaging_state.update({"running": True, "target": name,
                               "started_at": time.time(), "error": None})
    cfg = _load_config()
    centering = cfg.get("centering", {}) or {}
    stacking = cfg.get("stacking", {}) or {}

    def _num(source, key, default, cast):
        try:
            return cast(source.get(key, default))
        except (TypeError, ValueError):
            return cast(default)

    # The slew is fatal and the centring is not, so they cannot share a
    # handler: folded together, a mount that failed to move would fall through
    # to "stacking anyway" and spend the night imaging whatever it happened to
    # be pointing at, reporting success.
    provisional_slew = False
    try:
        with _device_lock:
            # slew_to_coordinates takes RA in HOURS, which is how the catalogue
            # stores it. _run_centering_bg takes DEGREES. Getting that wrong
            # points the telescope fifteen times too far round the sky.
            from alpaca.platesolve import angular_separation_arcmin
            center_tol = _num(centering, "tolerance_arcmin", 3.0, float)
            # If the mount already reports the target before the command, a
            # "success" may be a quiet at-target return with no movement:
            # treat it as provisional so the field must be confirmed.
            try:
                pre_error = angular_separation_arcmin(
                    float(_tel.ra()) * 15.0, float(_tel.dec()), ra * 15.0, dec)
            except Exception:
                pre_error = None
            slew_started = _tel.slew_to_coordinates(ra, dec)
            if (slew_started is True and isinstance(pre_error, (int, float))
                    and pre_error <= center_tol):
                logger.info(
                    "Imaging: mount already reported %.2f' from %s before the "
                    "slew -- field must be confirmed by plate solve", pre_error, name)
                provisional_slew = True
            quiet_error = None
            if slew_started is False:
                # This slew's own endpoint, read under the same device lock.
                try:
                    quiet_error = angular_separation_arcmin(
                        float(_tel.ra()) * 15.0, float(_tel.dec()),
                        ra * 15.0, dec)
                except Exception:
                    quiet_error = None
            if (slew_started is False and isinstance(quiet_error, (int, float))
                    and quiet_error <= center_tol):
                # The mount made no observable adjustment but already reports
                # a position inside the centering tolerance. Let centering's
                # plate solve verify the field rather than abandoning the run.
                logger.info(
                    "Imaging: mount did not visibly slew but reports %.2f' "
                    "from %s (tolerance %.2f') -- verifying by plate solve",
                    quiet_error, name, center_tol)
                slew_started = True
                provisional_slew = True
            if slew_started is False:
                try:
                    # A failed initial slew must not leave a tracking mount
                    # running when this imaging block exits before stacking.
                    _tel.park()
                except Exception as park_exc:
                    logger.error("Imaging: could not park after failed slew: %s", park_exc)
                raise RuntimeError(
                    "mount did not start the slew and is not at the requested target")
    except Exception as exc:
        logger.warning("Imaging: could not slew to %s: %s", name, exc)
        with _imaging_lock:
            _imaging_state.update({"running": False, "error": str(exc)[:300]})
        _telemetry.event("imaging_failed", severity="warning",
                         detail={"target": name, "error": str(exc)[:200]})
        return

    with _center_lock:
        run_before = _center_state.get("run_id")
    centering_raised = False
    try:
        _run_centering_bg(
            ra * 15.0, dec,
            _num(centering, "exposure_s", 3.0, float),
            _num(centering, "tolerance_arcmin", 3.0, float),
            _num(centering, "max_iterations", 4, int),
            _num(centering, "settle_s", 2.0, float),
        )
    except Exception as exc:
        centering_raised = True
        # Centring is an improvement, not a requirement: an uncentred frame is
        # still a frame, and giving up here would waste the rest of the night.
        logger.info("Imaging: centring on %s failed (%s) — stacking anyway",
                    name, exc)
    if provisional_slew:
        # The initial slew was only provisionally accepted (no visible move,
        # readback inside tolerance). Science stacking needs the field
        # established first: require THIS centering invocation to have solved
        # it -- never an earlier run's result left in the shared status.
        with _center_lock:
            own_run = (_center_state.get("run_id") != run_before
                       and _center_state.get("target_ra_deg") == ra * 15.0
                       and _center_state.get("target_dec_deg") == dec)
            center_result = (_center_state.get("result") or {}) if own_run else {}
        verified = (not centering_raised and own_run
                    and bool(center_result.get("success")))
        if not verified:
            busy_refusal = centering_raised and not own_run
            msg = ("mount did not visibly slew and centering could not "
                   "confirm the field"
                   + (" (centering was refused: device busy)" if busy_refusal else ""))
            logger.warning("Imaging: %s for %s — not stacking", msg, name)
            if not busy_refusal:
                # Centering ran and failed: nothing else owns the mount.
                try:
                    with _device_lock:
                        _tel.park()
                except Exception as park_exc:
                    logger.error("Imaging: could not park after unconfirmed field: %s",
                                 park_exc)
            with _imaging_lock:
                _imaging_state.update({"running": False, "error": msg})
            _telemetry.event("imaging_failed", severity="warning",
                             detail={"target": name, "error": msg})
            return

    try:
        exposure_s = _num(stacking, "exposure_s", 10.0, float)
        # Enough frames to run until dawn; the loop below is what actually
        # ends the block, on safety or a stand-down.
        n_frames = max(1, int((10 * 3600) / max(1.0, exposure_s)))
        threading.Thread(
            target=_run_stacking_bg,
            args=(n_frames, exposure_s,
                  max(1, _num(stacking, "preview_every", 1, int))),
            kwargs={"is_science_capture": True},
            daemon=True, name="imaging-stack",
        ).start()
    except Exception as exc:
        logger.warning("Imaging: could not start on %s: %s", name, exc)
        with _imaging_lock:
            _imaging_state.update({"running": False, "error": str(exc)[:300]})
        _telemetry.event("imaging_failed", severity="warning",
                         detail={"target": name, "error": str(exc)[:200]})
        return

    # Hold until safety, a stand-down, or dawn ends it. Checked on the same
    # cadence the scheduler uses so a stand-down stops imaging as fast as it
    # stops a research run.
    while not _sched_cancelled() and _tonight_allows_observing():
        if _safety_mgr is not None and not _safety_mgr.is_safe():
            logger.info("Imaging: stopping — %s",
                        _safety_mgr.status().get("reason") or "unsafe")
            break
        time.sleep(5)

    # Tell the background stacking thread to stop -- without this it keeps
    # calling _cam.expose() (sized for up to ~10h of frames) regardless of
    # why this loop exited, so the dashboard would report "imaging finished"
    # while the telescope kept exposing. Idempotent with the same flag
    # _on_cloud_tonight already sets when a stand-down arrives mid-imaging.
    with _stack_lock:
        _stack_state["cancelled"] = True
    try:
        if _cam is not None:
            _cam.abort_exposure()
    except Exception as exc:
        logger.debug("Imaging: abort on stop failed: %s", exc)
    try:
        if _tel is not None:
            with _device_lock:
                _tel.park()
    except Exception as exc:
        logger.debug("Imaging: park on stop failed: %s", exc)

    with _imaging_lock:
        _imaging_state["running"] = False
    logger.info("Imaging: finished on %s", name)
    _telemetry.event("imaging_finished", severity="info", detail={"target": name})


_imaging_lock = threading.Lock()
_imaging_state: dict = {"running": False, "target": "", "started_at": None,
                        "error": None}


def imaging_status() -> dict:
    with _imaging_lock:
        return dict(_imaging_state)


def _research_window_expired() -> bool:
    """True once tonight's research block has run its allotted hours.

    Only meaningful when the member asked for a bounded research block with
    imaging afterwards. An unbounded night never expires.
    """
    intent = _tonight_intent()
    proposal = intent.get("proposal") or {}
    if not proposal.get("imaging_after"):
        return False
    try:
        hours = float(proposal.get("research_hours") or 0.0)
    except (TypeError, ValueError):
        return False
    if hours <= 0:
        return False

    with _sched_lock:
        started = _sched_state.get("started_at")
    if not started:
        return False
    return (time.time() - float(started)) >= hours * 3600.0


def _auto_horizon_scan() -> None:
    """Default-parameter horizon scan, applied automatically on completion.

    Unlike the manual API (POST /api/safety/horizon-scan), this writes the
    result straight into config.yaml's horizon_mask -- there's no UI for a
    member to review/apply it, by design (see _on_cloud_location).
    """
    if _tel is None or _cam is None:
        logger.info("Skipping auto horizon scan: telescope/camera not connected")
        return
    _run_horizon_scan(
        floor_alt=25.0, start_alt=60.0, step_deg=5.0,
        exposure_s=5.0, star_threshold=5, settle_s=2.0,
    )
    with _scan_lock:
        result = _scan_state.get("result")
        error = _scan_state.get("error")
    if error or not result:
        logger.warning("Auto horizon scan produced no usable mask: %s", error)
        return
    try:
        cfg = _load_config()
        if "safety" not in cfg or cfg["safety"] is None:
            cfg["safety"] = {}
        cfg["safety"]["horizon_mask"] = result
        (cfg.get("observatory") or {}).pop("horizon_scan_needed", None)
        atomic_write_text("config.yaml", yaml.dump(
            cfg, default_flow_style=False, sort_keys=False, allow_unicode=True))
        if _safety_mgr is not None:
            _safety_mgr.set_horizon_mask(result)
        logger.info("Auto horizon scan applied new mask: %s", result)
    except Exception as exc:
        logger.warning("Could not persist auto horizon scan result: %s", exc)


# ── Background poller ──────────────────────────────────────────────────────────

_poller_stop = threading.Event()


_HEARTBEAT_INTERVAL = 300  # seconds between "all good" heartbeat log lines


def _emit_heartbeat() -> None:
    """Log a friendly status summary when all systems are nominal."""
    with _state_lock:
        tel  = _state["telescope"]
        cam  = _state["camera"]
        safe = _state["safety"]

    parts: list[str] = []

    if tel.get("connected"):
        ra      = tel.get("ra")
        dec     = tel.get("dec")
        parked  = tel.get("parked", False)
        slewing = tel.get("slewing", False)
        tracking = tel.get("tracking", False)
        if parked:
            tel_status = "parked"
        elif slewing:
            tel_status = "slewing"
        elif tracking:
            tel_status = "tracking"
        else:
            tel_status = "idle"
        if ra is not None and dec is not None:
            parts.append(f"telescope {tel_status} RA={ra:.4f}h Dec={dec:+.2f}°")
        else:
            parts.append(f"telescope {tel_status}")

    if cam.get("connected"):
        cam_name = cam.get("state_name", "Ready")
        parts.append(f"camera {cam_name.lower()}")

    if not parts:
        return  # nothing connected — skip heartbeat

    sun_el = safe.get("sun_elevation")
    if sun_el is not None:
        parts.append(f"sun {sun_el:+.1f}°")

    with _sched_lock:
        sched_running = _sched_state.get("running", False)
        sched_target  = _sched_state.get("current_target", "")
        sched_frame   = _sched_state.get("current_frame", 0)
        sched_total   = _sched_state.get("total_frames", 0)
        sched_phase   = _sched_state.get("current_phase", "")

    if sched_running and sched_target:
        if sched_phase == "exposing" and sched_total:
            parts.append(f"schedule: {sched_target} frame {sched_frame}/{sched_total}")
        elif sched_phase == "slewing":
            parts.append(f"schedule: slewing to {sched_target}")
        else:
            parts.append(f"schedule: {sched_target}")

    logger.info("Heartbeat — all systems nominal | %s", " | ".join(parts))


# Incremented each time a slew is accepted.  A status read that began under an
# older generation may predate the slew, so it cannot clear slewing (#208).
_slew_gen: int = 0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mark_slew_started() -> None:
    """Report slewing=true as soon as a slew is accepted (issue #208).

    The poller only refreshes once a second, so without this the status can
    say slewing=false right after a slew call returns.  updated_at is left
    alone: no device read happened, so ra/dec keep their true age.  Reads that
    began before this call are rejected via the slew generation counter.
    """
    global _slew_gen
    with _state_lock:
        _slew_gen += 1
        _state["telescope"]["slewing"] = True


def _add_telescope_age(snapshot: dict) -> None:
    """Add age_s (seconds since updated_at) to a status snapshot's telescope block."""
    tel = snapshot.get("telescope", {})
    age = None
    ts = tel.get("updated_at")
    if ts:
        try:
            age = round(max(0.0, (datetime.now(timezone.utc)
                                  - datetime.fromisoformat(ts)).total_seconds()), 3)
        except (TypeError, ValueError):
            age = None
    tel["age_s"] = age


def _refresh_telescope_state() -> None:
    """Read the mount directly and update _state (used by /api/status?fresh=true)."""
    if _tel is None:
        return
    with _state_lock:
        if not _state["telescope"]["enabled"]:
            return
    with _state_lock:
        gen = _slew_gen
    try:
        ra = float(_tel.ra())
        dec = float(_tel.dec())
        slewing = bool(_tel.is_slewing())
        parked = bool(_tel.is_parked())
        tracking = bool(_tel.is_tracking())
    except Exception as exc:
        logger.warning("Fresh telescope read failed; serving cached state: %s", exc)
        return
    with _state_lock:
        if not slewing and gen != _slew_gen:
            slewing = True  # read began before the slew was accepted
        _state["telescope"].update(
            connected=True, error=None, ra=ra, dec=dec, slewing=slewing,
            parked=parked, tracking=tracking, updated_at=_utc_now_iso(),
        )


def _poll_loop() -> None:
    _tel_connected_prev: Optional[bool] = None
    _cam_connected_prev: Optional[bool] = None
    _heartbeat_ticks = 0

    while not _poller_stop.is_set():
        with _state_lock:
            tel_enabled = _state["telescope"]["enabled"]
            cam_enabled = _state["camera"]["enabled"]

        if tel_enabled and _tel is not None:
            with _state_lock:
                read_gen = _slew_gen
            try:
                # Coerce to float here rather than storing the raw device
                # response: a malformed/non-numeric reply (firmware hiccup,
                # or in tests, a stray mock) would otherwise sit in
                # _state["telescope"]["ra"]/["dec"] until the next
                # successful poll and crash the first f"{ra:.4f}"-style
                # formatting of it (e.g. the manual-exposure target name)
                # with a confusing error far from this loop.
                ra       = float(_tel.ra())
                dec      = float(_tel.dec())
                slewing  = bool(_tel.is_slewing())
                parked   = bool(_tel.is_parked())
                tracking = bool(_tel.is_tracking())
                arm_state = _read_arm_state()
                with _state_lock:
                    if not slewing and read_gen != _slew_gen:
                        slewing = True  # read began before a slew was accepted (#208)
                    _state["telescope"].update(
                        connected=True, error=None, ra=ra, dec=dec,
                        slewing=slewing, parked=parked, tracking=tracking,
                        arm_state=arm_state, updated_at=_utc_now_iso(),
                    )
                _mark_link_ok("telescope")
                if _tel_connected_prev is False:
                    logger.info("Telescope connection restored")
                _tel_connected_prev = True
            except Exception as exc:
                from alpaca.telescope import is_transient_position_error
                if is_transient_position_error(exc):
                    # Seestar 1279 missing 'RA' key even after Telescope's own
                    # retries: keep the last position and do not report a
                    # connect failure (Starfront 2026-09-26, related #133).
                    logger.warning("Telescope position read transient (not a "
                                   "disconnect): %s", exc)
                else:
                    with _state_lock:
                        _tel_host = _state["server"]["address"] if _state["server"] else "?"
                        _tel_port = _state["server"]["port"] if _state["server"] else 0
                        _state["telescope"]["connected"] = False
                        _state["telescope"]["error"] = _friendly_conn_error(
                            "telescope", _tel_host, _tel_port, exc)
                    _mark_link_lost("telescope")
                    if _tel_connected_prev is True:
                        logger.warning("Telescope connection lost: %s", exc)
                    _tel_connected_prev = False

        if cam_enabled and _cam is not None:
            try:
                state     = _cam.camera_state()
                img_ready = _cam.image_ready()
                with _state_lock:
                    was_connected = bool(_state["camera"].get("connected"))
                    _state["camera"].update(
                        connected=True, state=state,
                        state_name=_CAMERA_STATES.get(state, "Unknown"),
                        image_ready=img_ready,
                    )
                    # Only clear error on reconnect. Successful ~1s status
                    # polls must not wipe expose operation failures that MCP
                    # callers need to observe after exposing goes false.
                    if not was_connected:
                        _state["camera"]["error"] = None
                _mark_link_ok("camera")
                if _cam_connected_prev is False:
                    logger.info("Camera connection restored")
                _cam_connected_prev = True
            except Exception as exc:
                with _state_lock:
                    _cam_host = _state["server"]["address"] if _state["server"] else "?"
                    _cam_port = _state["server"]["port"] if _state["server"] else 0
                    _state["camera"]["connected"] = False
                    _state["camera"]["error"] = _friendly_conn_error(
                        "camera", _cam_host, _cam_port, exc)
                _mark_link_lost("camera")
                if _cam_connected_prev is True:
                    logger.warning("Camera connection lost: %s", exc)
                _cam_connected_prev = False

        # Poll focuser position only when it isn't mid-autofocus (the sweep holds
        # _device_lock and drives the focuser itself; concurrent reads are skipped
        # to avoid contending with in-progress moves on stricter drivers).
        with _state_lock:
            foc_enabled = _state["focuser"]["enabled"]
            af_running  = _state["focuser"]["autofocus_running"]
        if foc_enabled and _foc is not None and not af_running:
            try:
                pos    = _foc.position()
                moving = _foc.is_moving()
                with _state_lock:
                    _state["focuser"].update(connected=True, error=None, position=pos, moving=moving)
            except Exception as exc:
                with _state_lock:
                    _foc_host = _state["server"]["address"] if _state["server"] else "?"
                    _foc_port = _state["server"]["port"] if _state["server"] else 0
                    _state["focuser"]["connected"] = False
                    _state["focuser"]["error"] = _friendly_conn_error(
                        "focuser", _foc_host, _foc_port, exc)

        if _safety_mgr is not None:
            try:
                with _state_lock:
                    gen_at_check = _safety_error_gen
                safety_snap = _safety_mgr.status()
                with _state_lock:
                    _state["safety"].update(safety_snap)
                    # Persistently clear a latched "Safety stop: …" banner once
                    # the live evaluation is safe again (issue #53) — but only
                    # when no fresher trip landed after this snapshot.
                    _clear_safety_stop_if_current(
                        safety_snap, gen_at_check=gen_at_check)
            except Exception:
                pass

        _heartbeat_ticks += 1
        if _heartbeat_ticks >= _HEARTBEAT_INTERVAL:
            _heartbeat_ticks = 0
            _emit_heartbeat()

        time.sleep(1.0)


_poller_thread: Optional[threading.Thread] = None
_poller_thread_lock = threading.Lock()


def _start_poller() -> None:
    """Start the device poll loop, ensuring only one instance ever runs.

    A quick disconnect→reconnect used to clear _poller_stop before the old
    poller thread observed it, leaving two loops polling the devices forever.
    """
    global _poller_thread
    with _poller_thread_lock:
        old = _poller_thread
        if old is not None and old.is_alive():
            _poller_stop.set()
            # A single hung device call can take up to its 10 s HTTP timeout;
            # wait it out rather than risk a second concurrent poller.
            old.join(timeout=15)
            if old.is_alive():
                # Leave _poller_stop set so the stuck thread exits when it can;
                # the next connect attempt will start a fresh poller.
                logger.warning("Previous poller thread did not exit — not starting another")
                return
        _poller_stop.clear()
        _poller_thread = threading.Thread(
            target=_poll_loop, daemon=True, name="alpaca-poller")
        _poller_thread.start()


# ── Config helper ──────────────────────────────────────────────────────────────

# Last successfully parsed config. A half-written or hand-mangled config.yaml
# must degrade to the previous good config, not crash whichever background
# loop happened to call _load_config() next (the cloud-disconnect watchdog
# reads it every 30 s and used to die permanently on a parse error).
_last_good_config: dict = {}
_config_parse_error_reported = False


def _load_config() -> dict:
    global _last_good_config, _config_parse_error_reported
    try:
        with open("config.yaml") as fh:
            cfg = yaml.safe_load(fh)
        if cfg is not None and not isinstance(cfg, dict):
            raise ValueError("config.yaml root must be a mapping")
        if _config_parse_error_reported:
            _config_parse_error_reported = False
            _telemetry.event("config_parse_recovered", severity="info")
    except FileNotFoundError:
        cfg = {}
    except Exception as exc:
        if not _config_parse_error_reported:
            _config_parse_error_reported = True
            _telemetry.event(
                "config_parse_failed", severity="error",
                detail={"error": str(exc)[:300],
                        "hint": "config.yaml is corrupt — using last good config"})
        cfg = copy.deepcopy(_last_good_config)
    _last_good_config = copy.deepcopy(cfg or {})
    cfg = enrich_config_with_location(cfg)
    return enrich_config_with_telescope(cfg)


# ── Pier cam (ZWO SDK live preview) ───────────────────────────────────────────

def _pier_cam_loop() -> None:
    global _pier_cam_frame

    cfg = _load_config()
    pc  = cfg.get("pier_cam", {})

    device_index  = int(pc.get("device_index", 0))
    exposure_us   = int(float(pc.get("exposure_ms", 80)) * 1000)
    gain          = int(pc.get("gain", 200))
    bin_size      = int(pc.get("bin", 2))
    jpeg_quality  = int(pc.get("jpeg_quality", 75))
    target_fps    = float(pc.get("target_fps", 10))
    sdk_lib       = str(pc.get("sdk_lib", "") or "")

    try:
        import zwoasi as asi
    except ImportError:
        logger.error("Pier cam: zwoasi not installed — run: pip install zwoasi")
        with _state_lock:
            _state["pier_cam"]["error"] = "zwoasi not installed"
        return

    if sdk_lib:
        try:
            asi.init(sdk_lib)
        except Exception as exc:
            logger.error("Pier cam: SDK init failed: %s", exc)
            with _state_lock:
                _state["pier_cam"]["error"] = f"SDK init: {exc}"
            return

    cam = None
    while not _pier_cam_stop.is_set():
        try:
            num = asi.get_num_cameras()
            if num == 0:
                raise RuntimeError("No ASI cameras detected")
            if device_index >= num:
                raise RuntimeError(f"device_index {device_index} >= cameras found ({num})")

            cam  = asi.Camera(device_index)
            info = cam.get_camera_property()
            logger.info("Pier cam: %s  (%dx%d)", info["Name"],
                        info["MaxWidth"], info["MaxHeight"])

            cam.set_control_value(asi.ASI_BANDWIDTHOVERLOAD, 80)
            cam.set_control_value(asi.ASI_GAIN, gain)
            cam.set_control_value(asi.ASI_EXPOSURE, exposure_us)

            w        = (info["MaxWidth"]  // bin_size) & ~3
            h        = (info["MaxHeight"] // bin_size) & ~1
            is_color = bool(info.get("IsColorCam", False))
            img_type = asi.ASI_IMG_RGB24 if is_color else asi.ASI_IMG_Y8
            cam.set_roi(width=w, height=h, bins=bin_size, image_type=img_type)
            cam.start_video_capture()

            with _state_lock:
                _state["pier_cam"].update(streaming=True, error=None)

            frame_interval = 1.0 / max(1.0, target_fps)
            next_frame     = time.monotonic()

            while not _pier_cam_stop.is_set():
                if _pier_cam_pause.is_set():
                    time.sleep(0.05)
                    next_frame = time.monotonic() + frame_interval
                    continue

                now = time.monotonic()
                if now < next_frame:
                    time.sleep(next_frame - now)
                    continue
                next_frame = time.monotonic() + frame_interval

                data = cam.capture_video_frame(timeout=int(exposure_us / 1000 + 2000))
                from PIL import Image as _PILImage
                mode = "RGB" if is_color else "L"
                img  = _PILImage.fromarray(data, mode)
                buf  = io.BytesIO()
                img.save(buf, format="JPEG", quality=jpeg_quality)
                with _pier_cam_frame_lock:
                    _pier_cam_frame = buf.getvalue()

        except Exception as exc:
            if _pier_cam_stop.is_set():
                break
            logger.warning("Pier cam: %s — retry in 5 s", exc)
            with _state_lock:
                _state["pier_cam"].update(streaming=False, error=str(exc))
            try:
                if cam is not None:
                    cam.stop_video_capture()
                    cam.close()
                    cam = None
            except Exception:
                pass
            time.sleep(5)

    with _state_lock:
        _state["pier_cam"]["streaming"] = False
    try:
        if cam is not None:
            cam.stop_video_capture()
            cam.close()
    except Exception:
        pass
    logger.info("Pier cam stopped")


# ── Setup assistant ───────────────────────────────────────────────────────────
# The pages and endpoints live in src/setup_assistant.py; this is only the glue
# that lets it read node state.

def _setup_state() -> dict:
    with _state_lock:
        telescope = dict(_state.get("telescope") or {})
        server = dict(_state.get("server") or {})
    if not (server.get("address") and server.get("port")):
        # A failed connect clears _state["server"], but the page still needs the
        # saved telescope's endpoint to offer a retry.
        try:
            saved = (_load_config().get("alpaca") or {}).get("default_server") or {}
        except Exception:
            saved = {}
        server = {"address": saved.get("address") or "",
                  "port": int(saved.get("port") or 0)}
    supervisor = _supervisor
    return {
        "connected": bool(telescope.get("connected")),
        "name": telescope.get("device_name") or "",
        "address": server.get("address") or "",
        "port": server.get("port") or 0,
        "error": telescope.get("error"),
        "found": list(supervisor.found) if supervisor is not None else [],
    }


setup_assistant.register(
    app,
    telescope_state=_setup_state,
    load_config=lambda: _load_config(),
    cloud=lambda: _cloud,
    set_observer=lambda lat, lon: (
        _safety_mgr.set_observer(lat, lon) if _safety_mgr is not None else None),
)


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/api/status")
def api_status():
    # Issue #208: ?fresh=true reads the mount directly instead of serving the
    # up-to-1 s-old poller copy.
    if str(request.args.get("fresh", "")).lower() in ("1", "true", "yes"):
        _refresh_telescope_state()
    with _state_lock:
        snapshot = copy.deepcopy(_state)
        gen_at_check = _safety_error_gen
    _add_telescope_age(snapshot)
    try:
        snapshot["control_lock"] = _control_lock.status(_request_client())
    except InvalidClient:
        snapshot["control_lock"] = _control_lock.status()
    if _commissioning is not None:
        snapshot["commissioning"] = _commissioning.status()
    # _state["error"] is written by _on_safety_unsafe() when a stop trips.
    # The poller clears it once safety.safe is true again; also clear here
    # (and persist) so a status read right after dawn-clear cannot race the
    # poller and still return the stale "Safety stop: dawn…" string (#53).
    # Generation-guard: a fresher emergency trip after this snapshot must not
    # be wiped by a stale safe reading.
    if (_safety_mgr is not None
            and str(snapshot.get("error") or "").startswith("Safety stop:")):
        live = _safety_mgr.status()
        if live.get("safe"):
            with _state_lock:
                _clear_safety_stop_if_current(live, gen_at_check=gen_at_check)
                snapshot["error"] = _state.get("error")
    # Issue #274: the running agent's own version, build and paths. Read from
    # this process rather than from the files on disk, because after a failed
    # update those disagree -- and that is when someone needs this.
    from src.app_version import info as _agent_info
    snapshot.update(_agent_info())
    snapshot["data_dir"] = str(pathlib.Path.cwd().resolve())
    snapshot["link"] = _link_status()
    # Issue #256: say so when the installed app this node restarts from is
    # gone, while this process can still answer.
    if _self_updater is not None:
        try:
            _self_updater.check_bundle()
            snapshot["self_update"] = _self_updater.status()
        except Exception as exc:
            logger.debug("self-update status failed: %s", exc)
    return jsonify(snapshot)


@app.route("/api/commissioning")
def api_commissioning():
    if _commissioning is None:
        return jsonify({"status": "unavailable"}), 503
    return jsonify(_commissioning.status())


@app.route("/api/commissioning/restart", methods=["POST"])
def api_commissioning_restart():
    if _commissioning is None:
        return jsonify({"error": "commissioning unavailable"}), 503
    _commissioning.restart()
    return jsonify({"ok": True, **_commissioning.evaluate()})


@app.route("/api/logs")
def api_logs():
    q: queue.Queue = queue.Queue(maxsize=400)
    with _subscribers_lock:
        history_snapshot = list(_log_history)
        _subscribers.append(q)
    for entry in history_snapshot:
        try:
            q.put_nowait(entry)
        except queue.Full:
            break

    def generate():
        try:
            while True:
                try:
                    entry = q.get(timeout=15)
                    yield f"data: {json.dumps(entry)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _subscribers_lock:
                try:
                    _subscribers.remove(q)
                except ValueError:
                    pass

    return Response(
        stream_with_context(generate()),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/logs/recent")
def api_logs_recent():
    """Recent log lines as JSON, newest last. ?lines=N (default 200, max 300).

    /api/logs is a Server-Sent Events stream that never ends -- right for a
    live-tailing dashboard, useless to anything that wants to read the log and
    move on. A non-streaming caller there just blocks until it times out, which
    is exactly what the MCP diagnose tool was doing.
    """
    try:
        lines = int(request.args.get("lines", 200))
    except (TypeError, ValueError):
        lines = 200
    lines = max(1, min(lines, 300))
    with _subscribers_lock:
        entries = list(_log_history)[-lines:]
    return jsonify({"lines": entries, "count": len(entries)})


@app.route("/api/discover", methods=["POST"])
def api_discover():
    cfg = _load_config()
    alpaca_cfg = cfg.get("alpaca", {})
    default_srv = alpaca_cfg.get("default_server")
    with _state_lock:
        connected_srv = _state["server"] if _state["connected"] else None
    logger.info("Starting LAN discovery…")
    servers = discover_servers(
        port=alpaca_cfg.get("discovery_port", 32227),
        timeout=alpaca_cfg.get("discovery_timeout", 5),
        configured_server=default_srv,
        connected_server=connected_srv,
        sweep_subnet=True,
    )
    return jsonify({"servers": servers, "default_server": default_srv})


_SEESTAR_AP_IP = "192.168.4.1"


def _friendly_conn_error(device: str, host: str, port: int, exc: Exception) -> str:
    """Turn a raw ALPACA connection exception into an actionable message for the UI."""
    exc_str = str(exc).lower()
    unreachable = (
        "timed out" in exc_str or "timeout" in exc_str or "refused" in exc_str or
        "no route to host" in exc_str or "network is unreachable" in exc_str or
        "connectionerror" in exc_str or "failed to establish a new connection" in exc_str
    )
    if unreachable:
        return (
            f"Can't reach the {device} right now. Make sure your telescope is turned "
            f"on and joined to the same Wi-Fi as this computer, then press \"Try "
            f"again\". This app keeps retrying on its own too. If the Wi-Fi changed, "
            f"it will look for the telescope again by itself."
        )
    logger.error("Connect failed for %s at %s:%d: %s", device, host, port, exc)
    return f"Can't reach the {device} at {host}:{port}. See the node log for details."


_ARM_NOT_SUPPORTED = "not supported"
_COVER_UNSUPPORTED_MSG = "This telescope does not support arm (cover) control"


def _cover_failure_reason(exc: Exception) -> str:
    """Why a cover request failed, without echoing raw exception text."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return f"the telescope answered HTTP {status}"
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code:
        return f"the telescope returned ALPACA error {code}"
    return "no usable answer from the telescope (see the node log)"


def _cover_is_unsupported(exc: Exception) -> bool:
    """Whether a failed connect means the device does not exist at all."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in (400, 404) or getattr(exc, "code", None) == NOT_IMPLEMENTED


def _read_arm_state():
    """Current arm_state for status, recording any read failure."""
    cover = _cover
    if cover is None:
        tel = _seestar_arm
        with _state_lock:
            if tel is None or _state["telescope"]["arm_busy"]:
                return _state["telescope"]["arm_state"]
        try:
            value = tel.arm_position()
        except Exception as exc:  # noqa: BLE001 - unknown, never a stale value
            logger.debug("Could not read the arm position: %s", exc)
            return None
        # arm_state is 1 closed, 2 moving, 3 open (or None when unknown).
        # Anything else cannot be serialised into /api/status.
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value
    try:
        state, error = cover.cover_state(), None
    except Exception as exc:
        state = None
        error = f"Could not read the arm state: {_cover_failure_reason(exc)}"
    with _state_lock:
        previous = _state["cover"]["error"]
        _state["cover"]["error"] = error
    if error and error != previous:
        logger.warning("%s", error)
    return state


def _connect_optional(key, cls, host, port, devices, api_ver):
    """Probe an optional device, recording supported/connected/error in status."""
    num = (devices.get(key) or {}).get("device_number", 0)
    label = "filter wheel" if key == "filterwheel" else key
    device, supported, error = None, True, None
    try:
        device = cls(host, port, num, api_ver)
        device.connect()
    except Exception as exc:
        logger.warning("No %s available: %s", label, exc)
        device = None
        supported = False if _cover_is_unsupported(exc) else None
        reason = _cover_failure_reason(exc)
        error = (f"This telescope does not offer a {label}: {reason}"
                 if supported is False
                 else f"Could not connect to the {label}: {reason}")
    with _state_lock:
        _state[key].update(enabled=device is not None, supported=supported,
                           connected=device is not None, error=error,
                           position=None)
        if key == "filterwheel":
            _state[key].update(name=None, names=[], reports_as={},
                               current_reports_as=None)
    return device


def _read_filter_wheel() -> None:
    """Refresh the filter wheel position and slot names in status."""
    wheel = _wheel
    if wheel is None:
        return
    try:
        names = wheel.filter_names()
        position = wheel.position()
    except Exception as exc:
        logger.warning("Could not read the filter wheel: %s", exc)
        with _state_lock:
            _state["filterwheel"].update(
                position=None, name=None, current_reports_as=None,
                error=f"Could not read the filter wheel: {_cover_failure_reason(exc)}")
        return
    name = names[position] if 0 <= position < len(names) else None
    reports_as = _filter_reporting_bands(names)
    with _state_lock:
        _state["filterwheel"].update(
            error=None, names=names, position=position, name=name,
            reports_as=reports_as,
            current_reports_as=reports_as.get(name) if name else None)
    if name and reports_as.get(name) is None:
        _warn_unmeasured_filter(name)


_unmeasured_filter_warned: set = set()


def _filter_reporting_bands(names) -> dict:
    """{slot: AAVSO band its frames are reported under, or None if refused}."""
    from src.calibration_identity import describe_slots
    phot = (_last_good_config or {}).get("photometry") or {}
    try:
        return describe_slots(phot, names)
    except Exception as exc:          # a malformed filter_bands must not kill the poller
        logger.warning("Could not map filter slots to bands: %s", exc)
        return {}


def _warn_unmeasured_filter(name: str) -> None:
    """Say once per slot, loudly, that its frames will not be measured."""
    if name in _unmeasured_filter_warned:
        return
    _unmeasured_filter_warned.add(name)
    from src.calibration_identity import unsupported_filter_message
    phot = (_last_good_config or {}).get("photometry") or {}
    if name.lower() == "dark":
        logger.warning("Filter wheel is on the dark slot: frames get no light "
                       "and photometry will reject them")
        return
    logger.warning("Filter wheel is on '%s'; photometry will reject its frames. %s",
                   name, unsupported_filter_message(phot, name))


@app.route("/api/filter", methods=["GET"])
def api_filter_get():
    _read_filter_wheel()
    with _state_lock:
        return jsonify(dict(_state["filterwheel"]))


@app.route("/api/filter", methods=["POST"])
def api_filter_set():
    wheel = _wheel
    if wheel is None:
        with _state_lock:
            reason = _state["filterwheel"]["error"]
        return jsonify({"error": reason or "Filter wheel not connected — "
                                           "connect to the telescope first"}), 400
    name = str((request.get_json(silent=True) or {}).get("name") or "").strip()
    _read_filter_wheel()
    with _state_lock:
        names = list(_state["filterwheel"]["names"])
    if name.lower() not in [n.lower() for n in names]:
        return jsonify({"error": "Unknown filter name", "names": names}), 400

    # A filter change mid-exposure or mid-run would silently change the band.
    with _sched_lock:
        busy = bool(_sched_state.get("running"))
    with _scan_lock:
        busy = busy or _scan_state["running"]
    with _focus_lock:
        busy = busy or _focus_state["running"]
    # Live stacking drops _device_lock between frames; one coadd, one filter.
    with _stack_lock:
        busy = busy or bool(_stack_state.get("running"))
    busy = busy or _manual_expose_owns_camera() or _science_capture_active()
    if busy or not _device_lock.acquire(blocking=False):
        return jsonify({"error": "Telescope is busy — wait for the current "
                                 "exposure or run to finish"}), 409
    try:
        wheel.set_position_by_name(name)
    except Exception as exc:
        logger.error("Filter change failed: %s", exc)
        return jsonify({"error": "Filter change failed: "
                                 f"{_cover_failure_reason(exc)}"}), 502
    finally:
        # Publish the settled name before a waiting capture can read it.
        _read_filter_wheel()
        _device_lock.release()
    with _state_lock:
        return jsonify({"ok": True, **_state["filterwheel"]})


@app.route("/api/connect", methods=["POST"])
def api_connect():
    data    = request.get_json(force=True) or {}
    host    = data.get("host", "")
    port    = int(data.get("port", 11111))

    if host == _SEESTAR_AP_IP:
        return jsonify({
            "error": (
                "Seestar is in Access Point (hotspot) mode — ALPACA is not active. "
                "Connect the Seestar to your home Wi-Fi via Station Mode in the Seestar "
                "App, then reconnect your computer to the same network and try again."
            )
        }), 400

    body, status = _do_connect(host, port,
                               set_as_default=bool(data.get("set_as_default", False)))
    return jsonify(body), status


def _attach_seestar_native_park(tel, host: str, device_name: str, cfg: dict) -> bool:
    """Enable native Seestar control for park and clock recovery.

    Only for a device whose ALPACA name identifies a Seestar, at a LAN
    address. Native park is used only if the ALPACA driver answers Park with 1024.
    Disable with seestar.native_park: false; seestar.rpc_key_path points at
    an operator-supplied key for firmware 7.18+ (none is shipped).
    """
    scfg = cfg.get("seestar") or {}
    if not scfg.get("native_park", True):
        return False
    try:
        from alpaca.discovery import is_verified_seestar
        if not is_verified_seestar(device_name):
            return False
        from alpaca.seestar_rpc import SeestarNativeMount, SeestarRpcError
        try:
            native = SeestarNativeMount(
                host,
                key_path=scfg.get("rpc_key_path") or None,
                timeout=float(scfg.get("native_park_timeout_s", 120)),
            )
        except SeestarRpcError as exc:
            logger.info("Seestar native park unavailable: %s", exc)
            return False
        tel.set_native_mount(native)
        logger.info("Seestar native control enabled (park and clock fallbacks)")
        return True
    except Exception as exc:  # noqa: BLE001 -- connect must not fail on this
        logger.warning("Could not enable Seestar native park: %s", exc)
        return False


def _do_connect(host: str, port: int, set_as_default: bool = False) -> tuple[dict, int]:
    """Connect telescope/camera/focuser/filter wheel/cover at *host:port*.

    Shared by the /api/connect route and the headless NodeSupervisor
    reconnect path, so a service restart at 2 a.m. re-establishes devices
    without anyone opening the browser dashboard.
    """
    global _tel, _cam, _cover, _foc, _wheel, _seestar_arm, _manual_disconnect
    _manual_disconnect = False
    _seestar_arm = None
    cfg     = _load_config()
    api_ver = cfg.get("alpaca", {}).get("api_version", 1)
    devices = cfg.get("devices", {})

    logger.info("Connecting to ALPACA server %s:%d", host, port)
    with _state_lock:
        _state["server"]    = {"address": host, "port": port}
        _state["connected"] = False

    tel_ok = cam_ok = False
    errors: list[str] = []

    if devices.get("telescope", {}).get("enabled", False):
        num = devices["telescope"].get("device_number", 0)
        try:
            _tel = Telescope(host, port, num, api_ver)
            _tel.connect()
            tel_ok = True
            _mark_link_ok("telescope")
            tel_device_name = ""
            tel_serial = ""
            try:
                from alpaca.discovery import _fetch_device_info
                _dinfo = _fetch_device_info(host, port)
                tel_device_name = _dinfo.get("device_name", "")
                tel_serial = _dinfo.get("serial", "")
            except Exception:
                pass
            with _state_lock:
                _state["telescope"].update(
                    enabled=True, connected=True, error=None,
                    device_name=tel_device_name, serial=tel_serial,
                )
            # Issue #204: save the name whenever one was read — a blank serial
            # (some Seestars report none) must not leave a stale label behind.
            obs_patch: dict = {}
            if tel_serial:
                obs_patch["telescope_serial"] = tel_serial
            if tel_device_name:
                obs_patch["telescope_name"] = tel_device_name
            if obs_patch:
                try:
                    from src.config_patch import apply_config_patch
                    apply_config_patch({"observatory": obs_patch})
                    logger.info("Telescope identified: %s (serial: %s)",
                                tel_device_name, tel_serial or "(none)")
                except Exception as exc:
                    logger.warning("Could not save telescope identity: %s", exc)
            _attach_seestar_native_park(_tel, host, tel_device_name, cfg)
            try:
                from alpaca.discovery import is_verified_seestar
                if is_verified_seestar(tel_device_name):
                    _seestar_arm = _tel
            except Exception:  # noqa: BLE001 -- connect must not fail on this
                pass
            if _safety_mgr is not None:
                _safety_mgr.attach_telescope(_tel)
            # A new connection starts a new sky-drift baseline (issue #347).
            _reset_sky_drift()
            # Issue #149: the Seestar forgets its clock/site on power-off.
            _sync_mount_site_time("connect")
        except Exception as exc:
            logger.error("Telescope connect failed: %s", exc)
            friendly = _friendly_conn_error("telescope", host, port, exc)
            errors.append(friendly)
            with _state_lock:
                _state["telescope"]["error"] = friendly
            _tel = None

    if devices.get("camera", {}).get("enabled", False):
        num = devices["camera"].get("device_number", 0)
        try:
            _cam = Camera(host, port, num, api_ver)
            _cam.connect()
            cam_ok = True
            _mark_link_ok("camera")
            with _state_lock:
                _state["camera"].update(enabled=True, connected=True, error=None)
        except Exception as exc:
            logger.error("Camera connect failed: %s", exc)
            friendly = _friendly_conn_error("camera", host, port, exc)
            errors.append(friendly)
            with _state_lock:
                _state["camera"].update(connected=False, error=friendly)
            _cam = None

    # Focuser and filter wheel are probed whatever config.yaml says: shipped
    # configs had them disabled, which left autofocus unusable (issue #201).
    _foc = _connect_optional("focuser", Focuser, host, port, devices, api_ver)
    _forget_focus_restore_target()
    _wheel = _connect_optional("filterwheel", FilterWheel, host, port, devices, api_ver)
    if _foc is not None:
        try:
            position = _foc.position()
            with _state_lock:
                _state["focuser"]["position"] = position
        except Exception as exc:
            logger.warning("Could not read the focuser position: %s", exc)
    if _wheel is not None:
        _read_filter_wheel()

    cover_enabled = bool(devices.get("covercalibrator", {}).get("enabled", False))
    _cover = None
    with _state_lock:
        _state["cover"].update(enabled=cover_enabled, connected=False, error=None)
        _state["telescope"]["arm_state"] = None
    if cover_enabled:
        num = devices["covercalibrator"].get("device_number", 0)
        try:
            cover = CoverCalibrator(host, port, num, api_ver)
            cover.connect()
            _cover = cover
            with _state_lock:
                _state["cover"]["connected"] = True
        except Exception as exc:
            logger.warning("CoverCalibrator connect failed (arm control unavailable): %s", exc)
            unsupported = _cover_is_unsupported(exc)
            reason = _cover_failure_reason(exc)
            with _state_lock:
                _state["cover"]["error"] = (
                    f"{_COVER_UNSUPPORTED_MSG}: {reason}" if unsupported
                    else f"Could not connect to the arm (cover): {reason}")
                if unsupported:
                    _state["telescope"]["arm_state"] = _ARM_NOT_SUPPORTED

    # A Seestar has no ALPACA cover device and its native port needs a signed
    # key on current firmware, so move the arm with ALPACA Park/Unpark on the
    # telescope device instead: Unpark opens it, Park folds it.
    if _seestar_arm is not None:
        with _state_lock:
            _state["cover"]["error"] = None
            _state["telescope"]["arm_state"] = None
            _state["telescope"]["arm_control"] = (
                "cover" if _cover is not None else "telescope")
    else:
        with _state_lock:
            _state["telescope"]["arm_control"] = (
                "cover" if _cover is not None else None)

    if not (tel_ok or cam_ok):
        with _state_lock:
            _state["connected"] = False
            _state["server"] = None
        if _cloud is not None:
            _cloud.request_heartbeat()
        return {"error": "No devices connected — " + "; ".join(errors)}, 502

    with _state_lock:
        _state["connected"] = True
    if _cloud is not None:
        _cloud.request_heartbeat()

    if set_as_default:
        try:
            from src.config_patch import apply_config_patch
            apply_config_patch(
                {"alpaca": {"default_server": {"address": host, "port": port}}})
            logger.info("Default ALPACA server set to %s:%d", host, port)
        except Exception as exc:
            logger.warning("Could not save default server: %s", exc)

    _parts = []
    if tel_ok:
        _parts.append("telescope")
    if cam_ok:
        _parts.append("camera")
    logger.info("Connected to %s:%d — %s", host, port, " + ".join(_parts))
    if errors:
        logger.warning("Connection warnings: %s", "; ".join(errors))
    _start_poller()
    threading.Thread(target=_auto_mount_and_watch, args=(host,), daemon=True,
                     name="smb-automount").start()
    return {"ok": True, "telescope": tel_ok, "camera": cam_ok, "errors": errors}, 200


# ── Supervisor glue ────────────────────────────────────────────────────────────
_supervisor: Optional[NodeSupervisor] = None

# True after an explicit user disconnect: the supervisor must not fight the
# member by silently reconnecting hardware they chose to release.
_manual_disconnect = False


# Devices the poller saw working and then lose contact.
_link_lost: set = set()
# Wall-clock time each device in _link_lost was first seen unreachable.
_link_lost_since: dict = {}


def _mark_link_lost(device: str) -> None:
    """Record that the poller lost contact with ``device`` (issue #266).

    One warning event per outage, not one per poll, so a read-timeout burst
    shows up as a single "link lost" in node events and /api/status rather
    than only as log lines.
    """
    first = device not in _link_lost
    _link_lost.add(device)
    if first:
        _link_lost_since[device] = time.time()
        try:
            _telemetry.event("link_lost", severity="warning", target=device,
                             detail={"device": device})
        except Exception:
            pass


def _mark_link_ok(device: str) -> None:
    """Record that ``device`` answers again (issue #266)."""
    if device not in _link_lost:
        return
    _link_lost.discard(device)
    since = _link_lost_since.pop(device, None)
    down_s = round(time.time() - since, 1) if since else None
    try:
        _telemetry.event("link_restored", severity="info", target=device,
                         detail={"device": device, "down_s": down_s})
    except Exception:
        pass


def _link_status() -> dict:
    """One answer to "is the node in contact with the telescope?" (#266).

    ``ok`` is false while the status poller cannot reach the telescope or
    camera. ``lost`` lists them, ``down_s`` says for how long, and
    ``message`` is a sentence an operator or agent can repeat. During an
    outage the node holds a schedule or live stack and the supervisor
    reconnects both devices.
    """
    now = time.time()
    lost = sorted(_link_lost)
    for dev in list(_link_lost_since):
        if dev not in _link_lost:
            _link_lost_since.pop(dev, None)
    since = {d: _link_lost_since.get(d) for d in lost}
    known = [t for t in since.values() if t]
    down_s = round(now - min(known), 1) if known else (0.0 if lost else None)
    out = {"ok": not lost, "lost": lost, "down_s": down_s,
           "since": ({d: datetime.fromtimestamp(t, timezone.utc).isoformat()
                      for d, t in since.items() if t} or None)}
    if lost:
        out["message"] = (
            f"No contact with the {' and '.join(lost)} for "
            f"{int(down_s or 0)} s; reconnecting. Schedules and live stacks "
            f"wait for the link.")
    return out


# Monotonic time the telescope was first seen unreachable (None = healthy).
_link_degraded_since: Optional[float] = None
# How long the telescope must stay unreachable before the supervisor reconnects,
# so one slow status poll does not tear down a working session.
_LINK_LOSS_GRACE_S = 45.0


def _supervisor_devices_ok() -> bool:
    """Whether the supervisor should consider device connectivity handled.

    A device object outlives its connection: after a telescope reboot or DHCP
    change ``_tel`` is still set while every call fails. Judge by whether the
    telescope answers, so the supervisor reconnects and rediscovers. A camera
    that drops on its own is retried by ``_supervisor_reconnect_camera``.
    """
    global _link_degraded_since
    if _manual_disconnect:
        return True  # user chose to disconnect — leave it alone
    if _tel is None and _cam is None:
        return False
    telescope = _load_config().get("devices", {}).get("telescope", {}) or {}
    if not telescope.get("enabled", False) or (
            _tel is not None and "telescope" not in _link_lost):
        _link_degraded_since = None
        return True
    if _link_degraded_since is None:
        _link_degraded_since = time.monotonic()
    if time.monotonic() - _link_degraded_since < _LINK_LOSS_GRACE_S:
        return True
    # Never swap device objects out from under a capture in progress.
    with _state_lock:
        return bool(_state["camera"].get("exposing")
                    or _sched_state.get("current_phase") == "exposing")


# How long a schedule holds for a lost device before trying the item anyway.
_SCHEDULE_LINK_WAIT_S = 600.0


def _wait_for_link() -> None:
    """Hold the schedule while a dropped telescope or camera is reconnected.

    Without this a few minutes of lost Wi-Fi fails every remaining item in
    seconds and the night is spent before the supervisor gets the link back.
    """
    if not _link_lost or _manual_disconnect:
        return
    logger.warning("Schedule: %s unreachable — holding up to %.0f s for "
                   "reconnect", ", ".join(sorted(_link_lost)),
                   _SCHEDULE_LINK_WAIT_S)
    # Leave the "exposing" phase, which blocks the supervisor's reconnect.
    with _sched_lock:
        _sched_state["current_phase"] = "reconnecting"
    deadline = time.monotonic() + _SCHEDULE_LINK_WAIT_S
    while (_link_lost and not _manual_disconnect and not _sched_cancelled()
           and _tonight_allows_observing() and time.monotonic() < deadline):
        time.sleep(1)
    if (not _link_lost and not _sched_cancelled()
            and _tonight_allows_observing()):
        # A rebooted mount comes back parked or not tracking.
        _sched_prepare_mount()


def _supervisor_connect(host: str, port: int) -> bool:
    # Serialized with captures, like the camera-only reconnect.
    with _device_lock:
        _body, status = _do_connect(host, port)
    return status == 200


def _supervisor_camera_ok() -> bool:
    """False when an enabled camera is down and should be retried."""
    if _manual_disconnect:
        return True
    if not (_load_config().get("devices", {}).get("camera", {}) or {}).get("enabled", False):
        return True
    with _state_lock:
        if not _state.get("server"):
            return True
        # Never swap the camera out from under a capture in progress.
        if _state["camera"].get("exposing") or _sched_state.get("current_phase") == "exposing":
            return True
        connected = bool(_state["camera"].get("connected"))
    return _cam is not None and connected


def _supervisor_reconnect_camera() -> bool:
    """Reconnect only the camera, serialized with every capture/device command."""
    global _cam
    # Live stacking, manual captures, and scheduled captures all hold this
    # lock while using the camera. Holding it across connect + replacement
    # prevents swapping _cam during a frame, and prevents a capture starting
    # between the ownership check and the replacement.
    with _device_lock:
        if _manual_disconnect:
            return False
        cfg = _load_config()
        if not (cfg.get("devices", {}).get("camera", {}) or {}).get("enabled", False):
            return False
        with _state_lock:
            srv = _state.get("server")
        if not srv:
            return False
        host, port = srv["address"], srv["port"]
        num = cfg.get("devices", {}).get("camera", {}).get("device_number", 0)
        cam = Camera(host, port, num, cfg.get("alpaca", {}).get("api_version", 1))
        try:
            cam.connect()
        except Exception as exc:
            # A slow failure from an old server must not overwrite the state
            # of a newer connection (or undo an explicit disconnect).
            with _state_lock:
                if not _manual_disconnect and _state.get("server") == srv:
                    _state["camera"]["connected"] = False
                    _state["camera"]["error"] = _friendly_conn_error(
                        "camera", host, port, exc)
            return False

        # Disconnect/switch can be requested while connect() is in flight.
        # Release the candidate if it no longer belongs to the active session.
        with _state_lock:
            stale = _manual_disconnect or _state.get("server") != srv
            if not stale:
                _cam = cam
                _state["camera"].update(enabled=True, connected=True, error=None)
        if stale:
            try:
                cam.disconnect()
            except Exception as exc:
                logger.warning("Could not release stale camera connection: %s", exc)
            return False

        logger.info("Camera reconnected to %s:%s", host, port)
        if _cloud is not None:
            _cloud.request_heartbeat()
        return True


def _supervisor_watcher_ok() -> bool:
    if _image_watcher is None:
        return False
    return (bool(getattr(_image_watcher, "_running", False))
            and os.path.isdir(getattr(_image_watcher, "_path", "")))


def _revive_image_watcher() -> bool:
    try:
        _ensure_fits_export_watcher()
    except Exception:
        pass
    """Re-mount the Seestar share if possible and restart the image watcher."""
    cfg = _load_config()
    iw_cfg = cfg.get("image_watcher", {}) or {}
    if not iw_cfg.get("enabled", False):
        return True
    with _state_lock:
        srv = _state.get("server") or {}
    host = srv.get("address") or cfg.get("alpaca", {}).get("default_server", {}).get("address")
    if host:
        mount_path = _try_mount_seestar_smb(host)
        if mount_path:
            _start_image_watcher_at(seestar_smb.watch_dir(mount_path))
            return True
    path = iw_cfg.get("watch_path", "")
    if path and os.path.isdir(path):
        _start_image_watcher_at(path)
        return True
    return False


@app.route("/api/disconnect", methods=["POST"])
def api_disconnect():
    global _tel, _cam, _cover, _foc, _wheel, _manual_disconnect
    _manual_disconnect = True
    _link_lost.clear()
    # Wait for any in-flight camera reconnect/capture before releasing devices.
    with _device_lock:
        with _state_lock:
            _server = _state.get("server") or {}
        _disc_host = _server.get("address", "")
        _disc_port = _server.get("port", "")
        _poller_stop.set()
        with _state_lock:
            _state["connected"] = False
            _state["telescope"]["connected"] = False
            _state["camera"]["connected"] = False
            _state["focuser"]["connected"] = False
            _state["filterwheel"].update(connected=False, supported=None, error=None,
                                         position=None, name=None, names=[],
                                         reports_as={}, current_reports_as=None)
            _state["server"] = None
        try:
            if _tel is not None:
                _tel.disconnect()
        except Exception:
            pass
        try:
            if _cam is not None:
                _cam.disconnect()
        except Exception:
            pass
        try:
            if _foc is not None:
                _foc.disconnect()
        except Exception:
            pass
        _forget_focus_restore_target()
        try:
            if _wheel is not None:
                _wheel.disconnect()
        except Exception:
            pass
        try:
            if _cover is not None:
                _cover.disconnect()
        except Exception:
            pass
        _tel   = None
        _cam   = None
        _cover = None
        _foc   = None
        _wheel = None
        with _state_lock:
            _state["telescope"]["arm_state"] = None
            _state["telescope"]["arm_busy"]  = False
            _state["cover"].update(connected=False, error=None)
    if _disc_host:
        logger.info("Disconnected from %s:%s", _disc_host, _disc_port)
    else:
        logger.info("Disconnected from ALPACA server")
    if _cloud is not None:
        _cloud.request_heartbeat()
    return jsonify({"ok": True})


@app.route("/api/telescope/unpark", methods=["POST"])
def api_unpark():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400

    def _do():
        with _state_lock:
            _state["telescope"]["busy"] = True
        try:
            with _device_lock:
                tel = _tel
                tel.unpark()
                _publish_park_state(tel)
            logger.info("Unpark complete — mount ready")
        except Exception as exc:
            logger.error("Unpark failed: %s", exc)
        finally:
            with _state_lock:
                _state["telescope"]["busy"] = False

    threading.Thread(target=_do, daemon=True, name="tel-unpark").start()
    logger.info("Unpark commanded")
    return jsonify({"ok": True})


# How long the park route waits for an outcome before replying "pending".
# A caller may ask to wait longer (the MCP node_park waits for a native
# Seestar park, which folds the arm in ~10-30 s), up to the cap.
_PARK_REPLY_WAIT_S = 5
_PARK_REPLY_WAIT_MAX_S = 110


def _publish_park_state(tel) -> None:
    """Give the safety status the mount's parked state after moving it."""
    if _safety_mgr is None:
        return
    try:
        _safety_mgr.record_park_state(tel, bool(tel.is_parked()))
    except Exception as exc:  # noqa: BLE001 - the next heartbeat retries
        logger.debug("Park state publish: atpark read failed: %s", exc)


@app.route("/api/telescope/park", methods=["POST"])
def api_park():
    tel = _tel
    if tel is None:
        return jsonify({"error": "Telescope not connected"}), 400

    body = request.get_json(silent=True)
    wait_s = float(_PARK_REPLY_WAIT_S)
    if isinstance(body, dict) and body.get("wait_s") is not None:
        try:
            wait_s = float(body["wait_s"])
        except (TypeError, ValueError):
            return jsonify({"error": "wait_s must be a number"}), 400
        if not math.isfinite(wait_s):
            return jsonify({"error": "wait_s must be a number"}), 400
        wait_s = min(max(wait_s, 0.0), float(_PARK_REPLY_WAIT_MAX_S))

    outcome: dict = {}

    def _do():
        with _state_lock:
            _state["telescope"]["busy"] = True
        try:
            with _device_lock:
                result = tel.park()
                detail = getattr(tel, "last_park_detail", None)
                if isinstance(detail, str) and detail:
                    outcome["detail"] = detail
                # Report the mount's own state after the park, not the
                # command's echo (issue #203).
                try:
                    outcome["parked"] = bool(tel.is_parked())
                    if _safety_mgr is not None:
                        _safety_mgr.record_park_state(tel, outcome["parked"])
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Park: atpark read failed: %s", exc)
                    outcome["parked"] = None
            outcome["result"] = result if isinstance(result, str) else "parked"
            if outcome["result"] == "tracking_stopped":
                logger.info("Park unavailable — tracking stopped instead (%s)",
                            outcome.get("detail", ""))
            else:
                logger.info("Park complete — mount stowed")
        except Exception as exc:
            outcome["result"] = "failed"
            outcome["error"] = str(exc)
            logger.error("Park failed: %s", exc)
        finally:
            with _state_lock:
                _state["telescope"]["busy"] = False

    t = threading.Thread(target=_do, daemon=True, name="tel-park")
    t.start()
    logger.info("Park commanded")
    # Park can take minutes on real hardware; wait so a fast outcome
    # (including the tracking-stopped fallback or a failure) is reported
    # truthfully instead of always claiming ok (issue #203).
    t.join(timeout=wait_s)
    if "result" not in outcome:
        return jsonify({"ok": True, "result": "pending", "parked": None})
    if outcome["result"] == "failed":
        return jsonify({"ok": False, "result": "failed",
                        "error": outcome.get("error", "")}), 500
    reply = {"ok": True, "result": outcome["result"],
             "parked": outcome.get("parked")}
    if "detail" in outcome:
        reply["detail"] = outcome["detail"]
    return jsonify(reply)


# Below the MCP tool's 60 s timeout, so a failed move is reported to the caller.
_ARM_REPLY_WAIT_S = 45
# How long the arm gets to reach the commanded position.
_ARM_MOVE_WAIT_S = 30.0


def _wait_for_arm(tel, target: int) -> bool:
    """True once the telescope itself reports the arm at *target*."""
    deadline = time.monotonic() + _ARM_MOVE_WAIT_S
    while True:
        if tel.arm_position() == target:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


def _goto_open_arm(tel) -> None:
    """Move a closed arm open with a goto, under the same gates as a slew.

    Caller holds ``_device_lock``. Raises with the reason when refused.
    """
    if _safety_mgr is not None and not _safety_mgr.is_safe():
        reason = _safety_mgr.status().get("reason") or "unknown"
        raise RuntimeError(f"the system is in an unsafe state ({reason})")
    if _stand_down_latched():
        raise RuntimeError(f"stood down ({_stand_down_latch_detail()})")
    lat, lon = _observer_lat_lon_from_disk()
    if lat == 0.0 and lon == 0.0:
        raise RuntimeError("opening the arm needs a goto, and the observer "
                           "location is not set")
    # 60 degrees up, due south in the north and due north in the south.
    az = 180.0 if lat >= 0 else 0.0
    if _safety_mgr is not None and not _safety_mgr.is_pointing_safe(60.0, az):
        raise RuntimeError("the horizon mask blocks the goto that opens the arm")
    _check_mount_idle_for_slew()
    _sync_mount_site_time("slew")
    _mark_pending_goto("arm_open")
    tel.begin_arm_open_goto(lat)
    _mark_slew_started()


def _command_arm_telescope(action: str, tel):
    """Open or close a Seestar's arm through ALPACA Unpark and Park."""
    outcome: dict = {}

    def _do():
        try:
            with _device_lock:
                if action == "open":
                    # A Seestar can accept Unpark and leave the arm closed.
                    tel.unpark()
                    opened = _wait_for_arm(tel, 3)
                    if not opened:
                        _goto_open_arm(tel)
                        opened = _wait_for_arm(tel, 3)
                    if opened:
                        outcome["arm_state"] = 3
                    else:
                        outcome["error"] = (
                            "the telescope accepted the command but the arm "
                            "did not open. Open it from the Seestar app.")
                else:
                    result = tel.park()
                    if result == PARK_PARKED and _wait_for_arm(tel, 1):
                        outcome["arm_state"] = 1
                    elif result == PARK_PARKED:
                        outcome["error"] = ("the telescope accepted Park but "
                                            "the arm did not close")
                    else:
                        outcome["error"] = (
                            getattr(tel, "last_park_detail", None)
                            or result or "the telescope did not park")
                _publish_park_state(tel)
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            outcome["error"] = str(exc)
        with _state_lock:
            _state["telescope"]["arm_busy"] = False
            # The arm may be part-way; do not claim a position we did not see.
            _state["telescope"]["arm_state"] = outcome.get("arm_state")

    with _state_lock:
        _state["telescope"]["arm_busy"] = True
        _state["telescope"]["arm_state"] = 2  # moving
    t = threading.Thread(target=_do, daemon=True, name="seestar-arm")
    t.start()
    logger.info("Arm %s commanded through telescope Park/Unpark", action)
    t.join(timeout=_ARM_REPLY_WAIT_S)
    if "arm_state" in outcome:
        return jsonify({"ok": True, "started": True,
                        "arm_state": outcome["arm_state"]})
    if "error" in outcome:
        logger.error("Arm %s failed: %s", action, outcome["error"])
        return jsonify({"error": f"Arm {action} failed: {outcome['error']}",
                        "arm_state": None}), 502
    # Still moving: the command was accepted; node_status shows arm_state 2.
    return jsonify({"ok": True, "started": True, "arm_state": 2})


def _command_arm(action: str):
    """Open or close the arm through the cover device or the telescope itself."""
    cover = _cover
    tel = _seestar_arm
    if cover is None and tel is None:
        with _state_lock:
            reason = _state["cover"]["error"]
            arm_state = _state["telescope"]["arm_state"]
        return jsonify({"error": reason or "CoverCalibrator not connected",
                        "arm_state": arm_state}), 400

    if cover is None:
        return _command_arm_telescope(action, tel)

    with _state_lock:
        _state["telescope"]["arm_busy"] = True
    try:
        (cover.open_cover if action == "open" else cover.close_cover)()
    except Exception as exc:
        logger.error("Arm %s failed: %s", action, exc)
        return jsonify({"error": f"Arm {action} failed: {_cover_failure_reason(exc)}"}), 502
    finally:
        with _state_lock:
            _state["telescope"]["arm_busy"] = False

    logger.info("Arm %s commanded", action)
    # The arm moves after the command returns; /api/status shows where it is.
    arm_state = _read_arm_state()
    with _state_lock:
        _state["telescope"]["arm_state"] = arm_state
    return jsonify({"ok": True, "started": True, "arm_state": arm_state})


@app.route("/api/arm/open", methods=["POST"])
def api_arm_open():
    return _command_arm("open")


@app.route("/api/arm/close", methods=["POST"])
def api_arm_close():
    return _command_arm("close")


def _site_source() -> str:
    """Where the configured site came from: manual, config, cloud,
    cloud_session, ip_geolocation (a guess) or unset."""
    obs = _load_config().get("observatory") or {}
    if obs.get("site_source"):
        return str(obs["site_source"])
    lat, lon = _observer_lat_lon_from_disk()
    return "config" if (lat or lon) else "unset"


def _site_report() -> dict:
    lat, lon, elev = _observer_site_from_disk()
    source = _site_source()
    if source == "ip_geolocation" and not (lat or lon):
        obs = _load_config().get("observatory") or {}
        lat, lon = obs.get("latitude"), obs.get("longitude")
    warnings = []
    if source == "ip_geolocation":
        warnings.append("The site is a guess from this computer's internet "
                        "address. Set the real one with node_set_site.")
    if not elev:
        warnings.append("Elevation is not set.")
    scan_needed = bool((_load_config().get("observatory") or {})
                       .get("horizon_scan_needed"))
    if scan_needed:
        warnings.append("The horizon mask is from the previous site. Run "
                        "node_horizon_scan_start when it is safe to move.")
    return {"latitude": lat, "longitude": lon, "elevation": elev,
            "horizon_scan_needed": scan_needed,
            "source": source, "warnings": warnings}


@app.route("/api/site")
def api_site_get():
    return jsonify(_site_report())


@app.route("/api/site", methods=["POST"])
def api_site_post():
    """Set the observatory site: config, live safety manager, mount, cloud."""
    data = request.get_json(silent=True) or {}
    try:
        lat = float(data["latitude"])
        lon = float(data["longitude"])
        elev = float(data["elevation"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "latitude, longitude and elevation must be numbers"}), 400
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and -430 <= elev <= 9000) \
            or (lat == 0 and lon == 0):
        return jsonify({"error": "latitude, longitude or elevation out of range"}), 400
    site = {"latitude": lat, "longitude": lon, "elevation": elev}
    old_lat, old_lon = _observer_lat_lon_from_disk()
    observatory = {**site, "site_source": "manual", "manual_site": site}
    # The horizon mask describes the old site's obstructions. A scan moves the
    # mount, so ask for one instead of starting it.
    if ((abs(old_lat - lat) > 0.01 or abs(old_lon - lon) > 0.01)
            and (_load_config().get("safety") or {}).get("horizon_mask")):
        observatory["horizon_scan_needed"] = True
    try:
        apply_config_patch({"observatory": observatory,
                            "safety": {"observer": site}})
    except Exception:
        logger.exception("Saving the observatory site failed")
        return jsonify({"error": "Could not save configuration"}), 500
    if _safety_mgr is not None:
        _safety_mgr.set_observer(lat, lon)
    mount = _sync_mount_site_time("site_changed") if _tel is not None else None
    cloud_updated = bool(_cloud is not None and _cloud.update_location(lat, lon, elev))
    return jsonify({**_site_report(), "mount_sync": mount,
                    "cloud_updated": cloud_updated})


@app.route("/api/telescope/site-time")
def api_telescope_site_time():
    """Read-only: the mount's UTCDate / site lat, lon, elevation + clock offset.

    ``clock_offset_s`` is device UTC minus node UTC (issue #149). ``configured``
    is what a sync would send, for comparison. Never writes to the device.
    """
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    try:
        with _device_lock:
            reading = _tel.read_site_and_time()
    except Exception as exc:
        logger.warning("Mount site/time read failed: %s", exc)
        return jsonify({"error": "Unable to read mount site/time"}), 500
    for attr, msg in sorted(((reading or {}).get("errors") or {}).items()):
        logger.info("Mount site/time read: %s failed: %s", attr, msg)
    lat, lon, elev = _observer_site_from_disk()
    reading = _public_site_time(reading) or {}
    reading["configured"] = {"latitude": lat, "longitude": lon, "elevation": elev,
                             "source": _site_source()}
    with _state_lock:
        reading["last_sync"] = copy.deepcopy(_state["telescope"].get("site_time"))
    return jsonify(reading)


@app.route("/api/telescope/site-time/sync", methods=["POST"])
def api_telescope_site_time_sync():
    """Push configured site + node UTC to the mount now, then read it back."""
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    result = _sync_mount_site_time("manual")
    if result is None:
        return jsonify({"error": "Mount site/time sync failed or observer "
                                 "location not configured — see node_logs"}), 500
    return jsonify(result)


#: Largest correction a sync may apply, in degrees. A sync rewrites the
#: mount's idea of where it points, so one far from the mount's current
#: readback is almost certainly a wrong or stale solve, or RA in the wrong unit
#: (issue #297). The Starfront offsets this exists for were ~2 and ~9 degrees.
MAX_MOUNT_SYNC_OFFSET_DEG = 15.0


def _sky_separation_deg(ra1_h: float, dec1_d: float,
                        ra2_h: float, dec2_d: float) -> float:
    """Great-circle separation in degrees between two (RA hours, Dec deg) points."""
    import math
    a1, d1 = math.radians(ra1_h * 15.0), math.radians(dec1_d)
    a2, d2 = math.radians(ra2_h * 15.0), math.radians(dec2_d)
    h = (math.sin((d2 - d1) / 2.0) ** 2
         + math.cos(d1) * math.cos(d2) * math.sin((a2 - a1) / 2.0) ** 2)
    return math.degrees(2.0 * math.asin(min(1.0, math.sqrt(h))))


@app.route("/api/telescope/sync", methods=["POST"])
def api_telescope_sync():
    """Sync the mount to a solved sky position (Alpaca SyncToCoordinates).

    Body: {"ra": <hours, 0 <= ra < 24>, "dec": <degrees>, "confirm": true}.
    RA is in HOURS, like /api/slew -- not degrees. Nothing moves; the mount's
    coordinate frame is rewritten so its readback matches ra/dec.
    Refused while a science capture runs, after a stand-down, while the
    mount slews, when the system is unsafe or the position is below the
    horizon, and when the correction exceeds MAX_MOUNT_SYNC_OFFSET_DEG
    (issue #297). Pass allow_large_offset=true with confirm=true to permit a
    larger correction after a blind solve shows the field tens of degrees
    from the mount readout (issue #339).
    """
    import math
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON body"}), 400
    if data.get("confirm") is not True:
        return jsonify({
            "error": "Mount sync rewrites the mount's coordinate frame and "
                     "needs confirm=true",
            "confirm_required": True,
        }), 400

    def _num(key):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            value = float(value)
        except OverflowError:   # e.g. a 400-digit JSON integer
            return None
        return value if math.isfinite(value) else None

    ra, dec = _num("ra"), _num("dec")
    if ra is None or dec is None:
        return jsonify({"error": "Invalid ra/dec: both must be finite numbers "
                                 "(ra in hours, dec in degrees)"}), 400
    if not (0.0 <= ra < 24.0):
        return jsonify({"error": "RA must be in hours, range [0, 24). "
                                 "Divide degrees by 15."}), 400
    if not (-90.0 <= dec <= 90.0):
        return jsonify({"error": "Dec must be in range [-90, 90] degrees"}), 400

    if _science_capture_active():
        return jsonify({
            "error": "Science capture active — refusing mount sync",
            "blocked": True,
        }), 409
    if _stand_down_latched():
        return jsonify({
            "error": f"Stood down — refusing mount sync "
                     f"({_stand_down_latch_detail()})",
            "blocked": True,
            "stood_down": True,
        }), 409
    rejection = _slew_rejection(ra, dec)
    if rejection is not None:
        msg = f"Mount sync rejected — {rejection}"
        logger.warning(msg)
        return jsonify({"error": msg, "blocked": True}), 403

    try:
        # _center_lock is the same lock /api/expose holds while it reserves the
        # camera, so an exposure either reserved first (refused here) or
        # starts after the sync and reads the cleared goto record.
        with _center_lock:
            if _center_state.get("running"):
                return jsonify({"error": "Auto-centering in progress — "
                                         "refusing mount sync",
                                "blocked": True}), 409
            if _science_capture_active():
                return jsonify({
                    "error": "Science capture active — refusing mount sync",
                    "blocked": True,
                }), 409
            with _device_lock:
                # Fail closed: unlike the slew routes, an unreadable or null
                # motion state is a refusal, not a pass. Read the raw value:
                # Telescope.is_slewing() coerces None to False.
                try:
                    slewing = _tel._c._get("slewing")
                except Exception as exc:
                    logger.warning("Mount sync refused: cannot read mount "
                                   "motion: %s", exc)
                    return jsonify({"error": "Cannot read whether the mount "
                                             "is slewing, so the sync is "
                                             "refused"}), 502
                if slewing is True:
                    return jsonify({
                        "error": "Mount is slewing. Wait for it to stop, then "
                                 "retry.",
                        "slewing": True, "retryable": True}), 409
                if slewing is not False:
                    return jsonify({"error": "Mount motion state is unknown, "
                                             "so the sync is refused"}), 502
                try:
                    before_ra, before_dec = float(_tel.ra()), float(_tel.dec())
                except Exception as exc:
                    logger.warning("Mount sync refused: cannot read mount "
                                   "position: %s", exc)
                    return jsonify({"error": "Cannot read the mount's current "
                                             "position, so the sync offset "
                                             "can't be checked"}), 502
                if not (math.isfinite(before_ra) and math.isfinite(before_dec)
                        and 0.0 <= before_ra < 24.0
                        and -90.0 <= before_dec <= 90.0):
                    return jsonify({"error": "Mount reported an invalid "
                                             "position, so the sync offset "
                                             "can't be checked"}), 502
                offset = _sky_separation_deg(before_ra, before_dec, ra, dec)
                allow_large = (data.get("allow_large_offset") is True
                               or str(data.get("allow_large_offset")).lower() == "true")
                if offset > MAX_MOUNT_SYNC_OFFSET_DEG and not allow_large:
                    msg = (f"Mount sync rejected — requested position is "
                           f"{offset:.1f}° from the mount's reported position "
                           f"(limit {MAX_MOUNT_SYNC_OFFSET_DEG:.0f}°). Check "
                           f"the solve and that RA is in hours.")
                    logger.warning(msg)
                    return jsonify({"error": msg, "blocked": True,
                                    "offset_deg": round(offset, 3)}), 422
                # A sync moves the mount's coordinate frame, so any recorded
                # goto is stale. Forget it BEFORE the driver call: if the mount
                # applies the sync but the reply is lost, the next expose must
                # guard the live position, not the old-frame goto (as in
                # centering). A refused sync just falls back to live coords.
                # The device lock may have been held (autofocus, ...) while a
                # stand-down latched: re-check right before acting.
                if _stand_down_latched():
                    return jsonify({
                        "error": f"Stood down — refusing mount sync "
                                 f"({_stand_down_latch_detail()})",
                        "blocked": True,
                        "stood_down": True,
                    }), 409
                # Safety may have tripped while this waited for the device
                # lock without latching a stand-down: gate again now.
                rejection = _slew_rejection(ra, dec)
                if rejection is not None:
                    msg = f"Mount sync rejected — {rejection}"
                    logger.warning(msg)
                    return jsonify({"error": msg, "blocked": True}), 403
                _forget_commanded_slew()
                _tel.sync_to_coordinates(ra, dec)
                try:
                    after_ra, after_dec = float(_tel.ra()), float(_tel.dec())
                except Exception:
                    after_ra = after_dec = None
    except Exception as exc:
        if (busy := _slew_busy_response(exc)) is not None:
            return busy
        logger.error("Mount sync failed: %s", exc)
        return jsonify({"error": "Mount refused the sync (see node_logs)",
                        "driver_refused": True}), 502
    logger.info("Mount synced via API: was RA=%.4f h Dec=%.4f°, now told "
                "RA=%.4f h Dec=%.4f° (offset %.3f°)",
                before_ra, before_dec, ra, dec, offset)
    return jsonify({
        "ok": True,
        "synced_ra_hours": ra,
        "synced_dec_deg": dec,
        "offset_deg": round(offset, 3),
        "large_offset": bool(offset > MAX_MOUNT_SYNC_OFFSET_DEG),
        "mount_before": {"ra_hours": before_ra, "dec_deg": before_dec},
        "mount_after": {"ra_hours": after_ra, "dec_deg": after_dec},
    })


@app.route("/api/telescope/tracking", methods=["POST"])
def api_tracking():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    data    = request.get_json(force=True) or {}
    enabled = bool(data.get("enabled", True))
    # The Seestar refuses tracking changes mid-slew (Alpaca ErrorNumber 1279,
    # "SET_SCOPE_SET_TRACK_STATE fail: fail to operate"). Say so plainly instead
    # of returning an opaque 500, so callers know to wait and retry.
    try:
        slewing = _tel.is_slewing() is True
    except Exception:
        slewing = False
    if slewing:
        return jsonify({
            "error": "Mount is slewing; tracking can't be changed until the "
                     "slew finishes. Poll status until slewing is false, "
                     "then retry.",
            "slewing": True,
            "retryable": True,
        }), 409
    try:
        with _device_lock:
            _tel.set_tracking(enabled)
    except Exception:
        logger.exception("Set tracking failed")
        return jsonify({
            "error": "Unable to set telescope tracking",
        }), 500
    body: dict = {"ok": True}
    if enabled:
        site_time = _sync_mount_site_time("tracking_on")
        # Issue #338: tracking is on, but say so if it will point wrong.
        if site_time and site_time.get("clock_corrected") is False:
            body["clock_corrected"] = False
            body["clock_offset_s"] = site_time.get("clock_offset_s")
            body["warning"] = site_time.get("warning") or (
                "Tracking is on, but the mount's clock is still wrong. "
                "Sync the mount time before observing.")
    logger.info("Tracking %s", "enabled" if enabled else "disabled")
    return jsonify(body)


class _MountAlreadySlewing(Exception):
    pass


def _check_mount_idle_for_slew() -> None:
    """Check live motion while the caller holds the device lock."""
    try:
        slewing = _tel.is_slewing()
    except Exception as exc:
        logger.debug("Could not read mount motion before slew: %s", exc)
        return
    if slewing is True:
        raise _MountAlreadySlewing()


def _slew_busy_response(exc: Exception):
    # The driver may detect motion before its Slewing property reflects it.
    driver_message = str(exc)
    if not isinstance(exc, _MountAlreadySlewing) and "equipment is moving" not in driver_message.lower():
        return None
    message = "Mount is already slewing. Wait for it to stop, then retry."
    return jsonify({"error": message, "slewing": True, "retryable": True}), 409


def _slew_failed_response(exc: Exception):
    message = "Telescope slew failed"
    return jsonify({"error": message}), 500


def _monitor_slew_residual(commanded_ra_h: float, commanded_dec_deg: float,
                           *, timeout_s: float = 90.0, slew_gen: int = None,
                           telescope=None, command_record=None) -> None:
    """Log the mount-reported residual after an equatorial goto settles.

    This is diagnostic against the mount's own RA/Dec readback. It does not
    establish physical sky position; use plate-solve centering for that.
    """
    telescope = _tel if telescope is None else telescope
    if telescope is None:
        return
    started_at = time.monotonic()
    deadline = started_at + timeout_s
    startup_deadline = started_at + 5.0
    # Require observed motion before interpreting idle reads as completion.
    # Some async drivers take a few seconds to report Slewing=True.
    slew_seen = False
    idle_reads = 0

    def _superseded() -> bool:
        if telescope is not _tel or (slew_gen is not None and slew_gen != _slew_gen):
            return True
        if command_record is not None:
            # A nudge or any other commanded move replaces the record without
            # advancing the slew generation; its endpoint is not ours.
            with _state_lock:
                if _state.get("last_commanded_slew") is not command_record:
                    return True
        return False

    while time.monotonic() < deadline:
        if _superseded():
            return
        try:
            # Validate raw Slewing before Telescope.is_slewing() coerces values.
            raw_slewing = telescope._c._get("slewing")
            if type(raw_slewing) is not bool:
                logger.warning("Slew residual unavailable: mount returned an invalid Slewing value")
                return
            slewing = raw_slewing
            if slewing:
                slew_seen = True
                idle_reads = 0
            else:
                if not slew_seen:
                    # Don't treat pre-motion idle reads as completion.
                    if time.monotonic() >= startup_deadline:
                        logger.warning(
                            "Slew residual unavailable: mount never reported motion after slew command"
                        )
                        return
                else:
                    idle_reads += 1
                    if idle_reads >= 2:
                        if _superseded():
                            return
                        actual_ra_h = float(telescope.ra())
                        actual_dec_deg = float(telescope.dec())
                        if _superseded():
                            return
                        if not (math.isfinite(actual_ra_h) and math.isfinite(actual_dec_deg)
                                and 0.0 <= actual_ra_h <= 24.0
                                and -90.0 <= actual_dec_deg <= 90.0):
                            logger.warning(
                                "Slew residual unavailable: mount returned an invalid "
                                "position readback (RA=%r h, Dec=%r°)",
                                actual_ra_h, actual_dec_deg,
                            )
                            return
                        from alpaca.platesolve import angular_separation_arcmin
                        residual_arcmin = angular_separation_arcmin(
                            actual_ra_h * 15.0, actual_dec_deg,
                            commanded_ra_h * 15.0, commanded_dec_deg,
                        )
                        residual_ra_h = (actual_ra_h - commanded_ra_h + 12.0) % 24.0 - 12.0
                        residual_dec_deg = actual_dec_deg - commanded_dec_deg
                        level = logging.WARNING if residual_arcmin > 10.0 else logging.INFO
                        logger.log(
                            level,
                            "Slew settled: mount-reported RA=%.6fh Dec=%+.6f°; "
                            "residual ΔRA=%+.6fh ΔDec=%+.6f° (%.2f′)%s",
                            actual_ra_h, actual_dec_deg, residual_ra_h,
                            residual_dec_deg, residual_arcmin,
                            " — plate solve required to confirm physical pointing"
                            if residual_arcmin > 10.0 else "",
                        )
                        return
        except Exception as exc:
            if _superseded():
                return
            logger.warning("Slew residual unavailable: %s", exc)
            return
        time.sleep(0.5)
    if not _superseded():
        logger.warning(
            "Slew residual unavailable: mount did not report a stable settled "
            "position within %.0fs", timeout_s,
        )


@app.route("/api/slew", methods=["POST"])
def api_slew():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    data = request.get_json(force=True) or {}
    # Issue #131: refuse uncommanded mid-expose gotos via the API (other MCP
    # agents / stray automation). force=true still allowed for recovery.
    if _science_capture_active() and not bool(data.get("force", False)):
        return jsonify({
            "error": "Science capture active — refusing slew (issue #131)",
            "blocked": True,
        }), 409
    if _stand_down_latched() and not bool(data.get("force", False)):
        return jsonify({
            "error": f"Stood down — refusing slew ({_stand_down_latch_detail()}) "
                     f"(issue #135)",
            "blocked": True,
            "stood_down": True,
        }), 409
    mode = data.get("mode", "eq")

    if mode == "altaz":
        try:
            alt = float(data["alt"])
            az  = float(data["az"])
        except (KeyError, ValueError):
            return jsonify({"error": "Invalid alt/az"}), 400
        if not (0.0 <= alt <= 90.0):
            return jsonify({"error": "Altitude must be in range [0, 90]"}), 400
        if not (0.0 <= az < 360.0):
            return jsonify({"error": "Azimuth must be in range [0, 360)"}), 400

        force = bool(data.get("force", False))

        # Safety gate — refuse to move while the system is unsafe
        if _safety_mgr is not None and not _safety_mgr.is_safe():
            reason = _safety_mgr.status().get("reason") or "unknown"
            msg = f"Slew rejected — system is in an unsafe state ({reason})"
            if not force:
                logger.warning(msg)
                return jsonify({"error": msg, "unsafe": True}), 403
            logger.warning("FORCED slew despite unsafe state: %s", reason)

        # Horizon-mask check
        if _safety_mgr is not None and not _safety_mgr.is_pointing_safe(alt, az):
            min_alt = _safety_mgr.min_safe_altitude(az)
            msg = (
                f"Slew rejected by horizon mask: "
                f"Alt {alt:.1f}° is below the {min_alt:.1f}° limit at Az {az:.1f}°"
            )
            if not force:
                logger.warning(msg)
                return jsonify({"error": msg, "horizon_blocked": True,
                                "min_safe_alt": round(min_alt, 1)}), 403
            logger.warning("FORCED slew past horizon mask: %s", msg)

        logger.info("Slewing: Alt=%.1f°  Az=%.1f°", alt, az)
        try:
            with _device_lock:
                _check_mount_idle_for_slew()
                _sync_mount_site_time("slew")
                # An Alt-Az goto has no RA/Dec record of its own; replace the
                # old one with a pending marker so a later expose waits for
                # the goto to finish and then guards the live position.
                _mark_pending_goto("api_slew_altaz")
                _tel.begin_slew_altaz(alt, az)
                _mark_slew_started()
        except Exception as exc:
            if (busy := _slew_busy_response(exc)) is not None:
                return busy
            logger.warning("Alt-Az slew not supported by driver (%s) — converting to RA/Dec", exc)
            cfg = _load_config()
            obs = cfg.get("safety", {}).get("observer", {})
            lat = float(obs.get("latitude", 0.0))
            lon = float(obs.get("longitude", 0.0))
            try:
                from astropy.coordinates import AltAz, EarthLocation, SkyCoord
                from astropy.time import Time
                import astropy.units as u
                location = EarthLocation(lat=lat * u.deg, lon=lon * u.deg)
                t = Time.now()
                altaz_frame = AltAz(obstime=t, location=location)
                coord = SkyCoord(alt=alt * u.deg, az=az * u.deg, frame=altaz_frame)
                eq = coord.icrs
                ra_h = float(eq.ra.deg) / 15.0
                dec_d = float(eq.dec.deg)
                with _device_lock:
                    _check_mount_idle_for_slew()
                    _mark_pending_goto("api_slew_altaz")
                    _tel.begin_slew(ra_h, dec_d)
                    _mark_slew_started()
                logger.info("Alt-Az fallback slew: RA=%.4f h  Dec=%.4f °", ra_h, dec_d)
            except Exception as exc2:
                if (busy := _slew_busy_response(exc2)) is not None:
                    return busy
                logger.error("Alt-Az fallback slew failed: %s", exc2)
                logger.exception("Alt-Az coordinate conversion failed")
                return _slew_failed_response(exc2)
    else:
        try:
            ra  = float(data["ra"])
            dec = float(data["dec"])
        except (KeyError, ValueError):
            return jsonify({"error": "Invalid ra/dec"}), 400
        if not (0.0 <= ra < 24.0):
            return jsonify({"error": "RA must be in range [0, 24)"}), 400
        if not (-90.0 <= dec <= 90.0):
            return jsonify({"error": "Dec must be in range [-90, 90]"}), 400

        force = bool(data.get("force", False))

        # Safety + horizon-mask gate (shared with the scheduler)
        rejection = _slew_rejection(ra, dec)
        if rejection is not None:
            msg = f"Slew rejected — {rejection}"
            if not force:
                logger.warning(msg)
                return jsonify({"error": msg, "blocked": True}), 403
            logger.warning("FORCED slew despite rejection: %s", rejection)

        logger.info("Slewing: RA=%.4f h  Dec=%.4f°", ra, dec)
        try:
            with _device_lock:
                _check_mount_idle_for_slew()
                _sync_mount_site_time("slew")
                _tel.begin_slew(ra, dec)
                _remember_commanded_slew(ra, dec, label="api_slew")
                # Capture ownership while still holding the device lock, so a
                # nudge cannot slip in and hand its record to this monitor.
                _mark_slew_started()
                slew_gen = _slew_gen
                telescope = _tel
                with _state_lock:
                    command_record = _state.get("last_commanded_slew")
            try:
                threading.Thread(
                    target=_monitor_slew_residual, args=(ra, dec),
                    kwargs={"slew_gen": slew_gen, "telescope": telescope,
                            "command_record": command_record},
                    name="slew-residual-monitor", daemon=True,
                ).start()
            except Exception as mon_exc:
                # The mount already accepted the slew; a diagnostic that cannot
                # start must not turn that into a reported failure.
                logger.warning("Slew residual monitoring unavailable: %s", mon_exc)
        except Exception as exc:
            if (busy := _slew_busy_response(exc)) is not None:
                return busy
            logger.error("Slew failed: %s", exc)
            logger.exception("Telescope slew failed")
            return _slew_failed_response(exc)

    return jsonify({"ok": True})


@app.route("/api/telescope/nudge", methods=["POST"])
def api_nudge():
    import math
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    data = request.get_json(force=True) or {}
    # Same mid-expose refuse as /api/slew (issue #131 / Starfront 2026-09-20).
    if _science_capture_active() and not bool(data.get("force", False)):
        return jsonify({
            "error": "Science capture active — refusing nudge (mid-expose hijack)",
            "blocked": True,
        }), 409
    direction = str(data.get("direction") or "").strip().upper()
    direction = {"NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W"}.get(
        direction, direction)
    if direction not in ("N", "S", "E", "W"):
        return jsonify(
            {"error": "direction must be N/S/E/W or north/south/east/west"}), 400
    # "arcsec" is what the MCP tool calls it; "step" is the older name.
    try:
        step_arcsec = float(data.get("arcsec", data.get("step", 60)))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid arcsec"}), 400
    if not (1 <= step_arcsec <= 3600):
        return jsonify({"error": "arcsec must be 1–3600"}), 400

    try:
        cur_ra  = _tel.ra()
        cur_dec = _tel.dec()
    except Exception as exc:
        logger.exception("Could not read telescope position")
        return jsonify({"error": "Could not read telescope position"}), 500

    step_deg = step_arcsec / 3600.0
    cos_dec  = math.cos(math.radians(cur_dec)) or 1e-9

    if direction == "N":
        new_ra, new_dec = cur_ra, min(90.0, cur_dec + step_deg)
    elif direction == "S":
        new_ra, new_dec = cur_ra, max(-90.0, cur_dec - step_deg)
    elif direction == "E":
        ra_delta = step_deg / (15.0 * cos_dec)
        new_ra   = (cur_ra - ra_delta) % 24.0
        new_dec  = cur_dec
    else:  # W
        ra_delta = step_deg / (15.0 * cos_dec)
        new_ra   = (cur_ra + ra_delta) % 24.0
        new_dec  = cur_dec

    rejection = _slew_rejection(new_ra, new_dec)
    if rejection is not None:
        msg = f"Nudge rejected — {rejection}"
        logger.warning(msg)
        return jsonify({"error": msg, "blocked": True}), 403

    try:
        with _device_lock:
            _tel.begin_slew(new_ra, new_dec)
            _remember_commanded_slew(new_ra, new_dec, label="nudge")
    except Exception as exc:
        logger.error("Nudge slew failed: %s", exc)
        logger.exception("Nudge slew failed")
        return jsonify({"error": "Nudge slew failed"}), 500

    # N/S stop at the pole, so report the size actually commanded.
    if direction in ("N", "S"):
        step_arcsec = round(abs(new_dec - cur_dec) * 3600.0, 3)
    logger.info("Nudge %s %.0f\" → RA=%.4f h  Dec=%.4f °", direction, step_arcsec, new_ra, new_dec)
    return jsonify({"ok": True, "direction": direction, "arcsec": step_arcsec,
                    "target_ra_hours": new_ra, "target_dec_deg": new_dec})


@app.route("/api/telescope/moveaxis", methods=["POST"])
def api_move_axis():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    data = request.get_json(force=True) or {}
    if _science_capture_active() and not bool(data.get("force", False)):
        return jsonify({
            "error": "Science capture active — refusing MoveAxis (mid-expose hijack)",
            "blocked": True,
        }), 409
    try:
        ra_rate  = float(data.get("ra_rate",  0))
        dec_rate = float(data.get("dec_rate", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid parameters"}), 400
    try:
        with _device_lock:
            # A hand-driven move has no target to return to, so drop the old
            # one first (even if only one axis then accepts); the next manual
            # expose guards wherever the mount ends.
            _forget_commanded_slew()
            _tel.move_axis(0, ra_rate)
            _tel.move_axis(1, dec_rate)
        return jsonify({"ok": True})
    except Exception as exc:
        logger.error("MoveAxis failed: %s", exc)
        logger.exception("Move-axis command failed")
        return jsonify({"error": "Move-axis command failed"}), 500


_DEFAULT_MAX_EXPOSURE_S = 30.0


def _configured_max_exposure_s() -> float:
    """Per-sub exposure cap from ``photometry.max_exposure_s`` (issue #296).

    ``_load_config()`` already fills an unset value from the telescope
    catalog, so the 30 s default only applies when the model is unknown.
    A non-numeric, non-finite or non-positive value falls back to the
    default rather than disabling the cap.
    """
    try:
        raw = (_load_config().get("photometry") or {}).get(
            "max_exposure_s", _DEFAULT_MAX_EXPOSURE_S)
        limit = float(raw)
    except Exception:
        return _DEFAULT_MAX_EXPOSURE_S
    if not math.isfinite(limit) or limit <= 0:
        return _DEFAULT_MAX_EXPOSURE_S
    return limit


def _set_expose_phase(req_id: str, phase: str, **extra) -> None:
    """Record where a manual exposure is (issue #272).

    ``camera.last_exposure`` used to say only done or not done, so a caller
    that gave up waiting could not tell an exposure from a wait for the
    camera, a slow download or a reconnect. Each step now names itself, with
    the time it started, so node_status and node_exposure_result can say what
    a slow exposure is waiting on.
    """
    now = time.time()
    with _state_lock:
        last = _state["camera"].get("last_exposure") or {}
        if last.get("request_id") != req_id or last.get("done"):
            return
        last["phase"] = phase
        last["phase_since"] = now
        started = last.get("started_ts")
        if not isinstance(started, (int, float)):
            started = now
        last["elapsed_s"] = round(now - started, 1)
        last.update(extra)


@app.route("/api/camera/expose", methods=["POST"])
def api_expose():
    if _cam is None:
        return jsonify({"error": "Camera not connected"}), 400

    data = request.get_json(force=True) or {}
    # The MCP client posts "seconds" (see telescope_mcp/tools/hardware.py
    # node_expose); accept both keys so a mismatch doesn't silently fall back
    # to a 1s exposure (issue #48).
    duration = float(data.get("duration", data.get("seconds", 1.0)))
    binning  = int(data.get("binning", 1))
    count    = int(data.get("count", 1))
    # Optional VSX name / AUID so OBJECT is not stuck as "Manual RA …" (#89).
    expose_target = _normalize_target_override(
        data.get("target_name"), data.get("target"),
        data.get("object"), data.get("auid"),
    )

    if duration <= 0:
        return jsonify({"error": "Duration must be > 0"}), 400
    if binning < 1:
        return jsonify({"error": "Binning must be >= 1"}), 400
    if count < 1:
        return jsonify({"error": "count must be >= 1"}), 400
    if count > 50:
        return jsonify({"error": "count must be <= 50"}), 400

    # Enforce the configured sub-frame cap: node_expose took a 60 s frame on
    # a node configured with max_exposure_s: 30 (issue #296).  Reject before
    # reserving the capture latch so nothing is started.
    max_exposure_s = _configured_max_exposure_s()
    if not math.isfinite(duration) or duration > max_exposure_s:
        return jsonify({
            "ok": False,
            "error": (f"Requested exposure {duration:g} s exceeds "
                       f"max_exposure_s {max_exposure_s:g} s; request "
                       f"{max_exposure_s:g} s or less"),
            "code": "exposure_exceeds_max",
            "requested_exposure_s": duration if math.isfinite(duration) else None,
            "max_exposure_s": max_exposure_s,
        }), 400

    # Fail-fast budget: exposure + modest readout, not the camera's 120 s
    # default which left MCP callers watching exposing:true for minutes with
    # an empty fits list after a bad center (issue #52).
    readout_timeout = float(data.get("readout_timeout", max(20.0, min(45.0, duration + 15.0))))

    # Reserve exposing atomically so concurrent requests cannot both pass the
    # in-progress check before either worker starts (and then collide on paths).
    #
    # A held lock is not automatically a live capture: if the worker thread
    # that set it never reached its `finally` (e.g. a device call hung past
    # its own timeout), the latch is stuck and would otherwise require a
    # human to run node_abort_exposure + node_schedule_abort and restart the
    # process before the camera became usable again (issue #95).  Detect that
    # case here and reclaim the lock instead of rejecting the request.
    # Auto-centering moves the mount and uses the camera; an expose started
    # now would capture an intermediate pointing as its guard.
    # The check and the exposing latch share one _center_lock hold, and
    # /api/center/run claims its run under the same lock after checking the
    # latch, so the two can't both start.
    stale_reclaim = False
    with _center_lock:
        if _center_state.get("running"):
            return jsonify({"error": "Auto-centering in progress — expose "
                                     "once it finishes"}), 409
        with _state_lock:
            if _state["camera"]["exposing"]:
                if not _exposure_lock_is_stale(_state["camera"]):
                    return jsonify({"error": "Exposure already in progress"}), 409
                stale_reclaim = True
                logger.warning(
                    "Stale capture lock detected (held %.0fs, budget %.0fs) — "
                    "clearing automatically instead of requiring a manual "
                    "abort + restart (issue #95)",
                    time.time() - (_state["camera"].get("exposure_start_ts") or time.time()),
                    (_state["camera"].get("exposure_duration") or 0.0)
                    + (_state["camera"].get("exposure_readout_timeout") or 120.0)
                    + _STALE_EXPOSURE_GRACE_S,
                )
            # A new generation invalidates any earlier worker thread's `finally`
            # block, so a stale thread that eventually wakes up cannot clobber
            # this (or a later) exposure's state (issue #95).
            my_generation = _state["camera"].get("exposure_generation", 0) + 1
            _state["camera"]["exposure_generation"] = my_generation
            _state["camera"]["exposing"]           = True
            _state["camera"]["exposure_start_ts"]  = time.time()
            _state["camera"]["exposure_duration"]  = duration
            _state["camera"]["exposure_readout_timeout"] = readout_timeout
            _state["camera"]["error"]              = None
            _state["image_captured"]               = False

    if stale_reclaim:
        # Best-effort: stop whatever the camera thinks it's doing and signal
        # any surviving worker thread to stop.  Mirrors /api/camera/abort,
        # which intentionally bypasses _device_lock so it can preempt a
        # worker that is holding it.
        _expose_cancel.set()
        try:
            _cam.abort_exposure()
        except Exception:
            logger.exception(
                "Best-effort abort of stale capture lock failed (issue #95) "
                "— proceeding with the new exposure anyway")

    req_id = uuid.uuid4().hex[:10]
    with _state_lock:
        _state["camera"]["last_exposure"] = {
            "request_id": req_id, "done": False, "fits_written": [], "error": None,
            "phase": "starting", "phase_since": time.time(),
            "started_ts": time.time(), "elapsed_s": 0.0,
            "frame": 0, "count": count, "duration": duration}

    def _do():
        _pier_cam_pause.set()
        _expose_cancel.clear()
        time.sleep(0.15)
        fits_written: list[str] = []
        last_error: Optional[str] = None
        guard_error: Optional[str] = None
        # Commanded pointing for mid-expose park detection (issues #120/#123).
        # Prefer the last successful /api/slew; fall back to live ALPACA RA/Dec
        # at expose start (operator just slewed to SS Cyg / T CrB).
        cmd_ra, cmd_dec = _commanded_slew_radec()
        if cmd_ra is None or cmd_dec is None:
            # No recorded goto: guard the live position and record it. A
            # recorded goto is kept as is, so a centering's sky target
            # (sky_ra/sky_dec) still reaches a later coadd. Wait out a goto
            # first (an Alt-Az slew leaves no record), or the guard would
            # hold a point on the way.
            _set_expose_phase(req_id, "waiting_for_mount")
            cmd_ra, cmd_dec, guard_error = _capture_live_guard()

        def _cancel_if_parked_or_abort() -> bool:
            if _expose_cancel.is_set():
                return True
            if (cmd_ra is not None and cmd_dec is not None
                    and _mount_left_target(cmd_ra, cmd_dec)):
                logger.error(
                    "Manual expose: mount left target mid-expose "
                    "(park/uncommanded slew) — aborting (issues #120/#123)",
                )
                return True
            return False

        def _reslew_manual(reason: str) -> bool:
            if _tel is None or cmd_ra is None or cmd_dec is None:
                return False
            logger.warning(
                "Manual expose: reslewing to RA=%.4fh Dec=%+.4f° after %s "
                "(issues #120/#123)",
                cmd_ra, cmd_dec, reason,
            )
            try:
                # Clear firmware capture-active before recovery goto so the
                # next StartExposure does not 1279 (Starfront 2026-09-20).
                _clear_latch_before_recovery_slew(label=f"manual-{reason}")
                with _device_lock:
                    _tel.begin_slew(cmd_ra, cmd_dec)
                if not _wait_slew_complete(timeout=180.0):
                    return False
                return _verify_pointing(
                    cmd_ra, cmd_dec, label=f"manual-reslew-{reason}")
            except Exception as reslew_exc:
                logger.error("Manual expose reslew failed: %s", reslew_exc)
                return False

        def _one_frame(fits_save_path: str) -> Optional[str]:
            """Expose + at-ImageReady gate + download. May raise."""
            # Check the pointing the moment ImageReady fires: the Seestar can
            # jump to a stale position as soon as it has read the frame out,
            # while it still says EXPOSING (#120, #128), and a check after
            # expose() returns would throw that on-target frame away.
            at_ready: dict = {}

            def _gate_at_image_ready() -> None:
                if cmd_ra is not None and cmd_dec is not None:
                    at_ready["on_target"] = _verify_pointing(
                        cmd_ra, cmd_dec,
                        label=f"at-ImageReady manual {expose_target or ''}")

            # Something else (a schedule, a stack, centering) may hold the
            # camera: say so rather than look like a slow exposure (#272).
            _set_expose_phase(req_id, "waiting_for_camera")
            with _device_lock:
                _set_expose_phase(req_id, "exposing")
                _cam.set_binning(binning)
                _cam.expose(
                    duration=duration, light=True,
                    readout_timeout=readout_timeout,
                    cancel_check=_cancel_if_parked_or_abort,
                    on_image_ready=_gate_at_image_ready,
                    stop_check=_expose_cancel.is_set,
                )
                if "on_target" not in at_ready:
                    _gate_at_image_ready()
                if at_ready.get("on_target") is False:
                    raise ExposureCancelled(
                        "pointing off-target at ImageReady (issues #120/#123)"
                    )
                _set_expose_phase(req_id, "downloading")
                return _capture_image(
                    fits_path=fits_save_path, exp_dur=duration, target=target)

        def _run_frame_with_recovery(fits_save_path: str) -> Optional[str]:
            """One science frame with park-reslew + camera-drop reconnect (issue #123)."""
            attempts = 0
            while attempts < 2:
                attempts += 1
                try:
                    return _one_frame(fits_save_path)
                except ExposureCancelled:
                    if _expose_cancel.is_set():
                        raise
                    # Park / uncommanded slew mid-expose or at ImageReady.
                    if pathlib.Path(fits_save_path).exists():
                        try:
                            pathlib.Path(fits_save_path).unlink()
                        except Exception:
                            pass
                    if attempts >= 2:
                        raise
                    _set_expose_phase(req_id, "retrying",
                                      retry_reason="mount left the target")
                    if not _reslew_manual("mid-expose-abort"):
                        raise
                    logger.info(
                        "Manual expose: retrying frame after reslew (issue #123)")
                except Exception as exc:
                    if not _camera_unreachable_exc(exc):
                        raise
                    logger.error(
                        "Manual expose: camera dropped (%s) — attempting "
                        "reconnect (issue #123)", exc,
                    )
                    if pathlib.Path(fits_save_path).exists():
                        try:
                            pathlib.Path(fits_save_path).unlink()
                        except Exception:
                            pass
                    if attempts >= 2:
                        raise
                    _set_expose_phase(req_id, "reconnecting_camera",
                                      retry_reason=str(exc)[:200])
                    if not _reconnect_camera_after_drop(
                            reason=str(exc)[:200],
                            cancel_check=_expose_cancel.is_set):
                        raise
                    # Firmware often parks when the camera link drops.
                    if (cmd_ra is not None and cmd_dec is not None
                            and _mount_left_target(cmd_ra, cmd_dec)):
                        if not _reslew_manual("camera-drop-park"):
                            raise RuntimeError(
                                "Camera reconnected but reslew after park failed "
                                f"(issues #120/#123): {exc}"
                            ) from exc
                    logger.info(
                        "Manual expose: retrying frame after camera reconnect "
                        "(issue #123)")
            return None

        try:
            if _expose_cancel.is_set():
                raise ExposureCancelled("Exposure cancelled")
            if guard_error:
                raise RuntimeError(guard_error)
            with _state_lock:
                ra = _state["telescope"].get("ra")
            if expose_target:
                target = expose_target
            else:
                target = f"Manual RA {ra:.4f}h" if ra is not None else "Manual"
            safe_tgt = "".join(
                c if c.isalnum() or c in "-_ " else "_" for c in target
            ).strip() or "Manual"

            cfg = _load_config()
            export_dir = (cfg.get("photometry", {}) or {}).get("fits_export", {}).get(
                "export_dir", "fits_export")
            date_dir = pathlib.Path(export_dir) / _fits_export_night_utc()

            for frame in range(1, count + 1):
                if _expose_cancel.is_set():
                    raise ExposureCancelled("Exposure cancelled")
                with _state_lock:
                    # A later request may have reclaimed the lock as stale
                    # (issue #95) while this multi-frame capture was still
                    # running — stop touching hardware/state for a run that
                    # is no longer the authoritative one.
                    if _state["camera"].get("exposure_generation") != my_generation:
                        raise ExposureCancelled("Exposure superseded by a newer request")
                    _state["camera"]["exposure_start_ts"] = time.time()
                    _state["camera"]["exposure_duration"] = duration
                    _le = _state["camera"].get("last_exposure") or {}
                    if _le.get("request_id") == req_id:
                        _le["frame"] = frame
                # Request id + ns timestamp: frame counters restart at 1 and
                # 1s resolution alone is not unique under concurrent callers.
                fits_save_path = str(
                    date_dir / f"{safe_tgt}_{frame:02d}_{req_id}_{time.time_ns()}.fits"
                )
                b64 = _run_frame_with_recovery(fits_save_path)
                if b64:
                    _store_history_image(target, duration, binning, frame, count, b64)
                    with _state_lock:
                        _state["image_captured"] = True
                if pathlib.Path(fits_save_path).exists():
                    fits_written.append(fits_save_path)
                    logger.info(
                        "Manual exposure %d/%d complete — FITS %s",
                        frame, count, fits_save_path)
                    # Manual frames land in fits_export/; also enqueue so
                    # photometry does not depend solely on the MyWorks watcher
                    # (issue #70). Never enqueue a previous night's FITS (#123).
                    if _is_previous_night_fits(fits_save_path):
                        logger.error(
                            "Refusing to enqueue previous-night FITS %s (issue #123)",
                            fits_save_path,
                        )
                    else:
                        try:
                            _enqueue_photometry(
                                fits_save_path,
                                target_name=expose_target or None,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Manual FITS photometry enqueue failed: %s", exc)
                else:
                    last_error = (
                        f"Exposure {frame}/{count} finished (ImageReady) but "
                        f"no FITS was written to fits_export "
                        f"({fits_save_path}) — photometry not enqueued "
                        f"(issue #122)"
                    )
                    logger.error(last_error)
                    break
        except ExposureCancelled:
            logger.warning("Manual exposure aborted")
            last_error = "cancelled"
        except Exception as exc:
            last_error = str(exc)
            logger.error("Exposure failed: %s", exc)
        finally:
            with _state_lock:
                # If a later request already reclaimed the lock as stale
                # (issue #95), this thread no longer owns the "exposing"
                # latch — clearing it here would clobber the newer, live
                # exposure's state instead of this dead one's.
                if _state["camera"].get("exposure_generation") == my_generation:
                    _state["camera"]["exposing"]          = False
                    _state["camera"]["exposure_start_ts"] = None
                    _state["camera"]["exposure_duration"] = None
                    _state["camera"]["exposure_readout_timeout"] = None
                    if last_error and last_error != "cancelled":
                        _state["camera"]["error"] = last_error[:500]
                    elif not fits_written and last_error != "cancelled":
                        # Issue #122: ImageReady / expose finished with an
                        # empty fits_written must never leave camera.error
                        # silent — operators otherwise see a green expose
                        # with no science frame and no photometry.
                        silent = (
                            "Exposure finished (ImageReady) but fits_written empty "
                            "— no science FITS under fits_export (issue #122)"
                        )
                        _state["camera"]["error"] = silent
                        logger.error(silent)
                    elif fits_written:
                        _state["camera"]["error"] = None
                    _prev_le = _state["camera"].get("last_exposure") or {}
                    _started = _prev_le.get("started_ts") or time.time()
                    _state["camera"]["last_exposure"] = {
                        "request_id": req_id, "done": True,
                        "fits_written": [os.path.relpath(p) for p in fits_written],
                        "error": (last_error or (None if fits_written
                                  else "no FITS was written")),
                        "phase": "done", "phase_since": time.time(),
                        "started_ts": _started,
                        "elapsed_s": round(time.time() - _started, 1),
                        "frame": _prev_le.get("frame"), "count": count,
                        "duration": duration}
            # Issue #133/#127: release Seestar firmware capture-active so the
            # next StartExposure within ~5s succeeds without manual abort.
            try:
                if _cam is not None and hasattr(_cam, "clear_capture_latch"):
                    _cam.clear_capture_latch(settle_s=8.0)
            except Exception as latch_exc:
                logger.warning("Post-expose clear_capture_latch failed: %s", latch_exc)
            _pier_cam_pause.clear()

    threading.Thread(target=_do, daemon=True, name="cam-expose").start()
    logger.info(
        "Exposure started: %.2f s  binning %dx%d  count=%d  readout_timeout=%.0fs",
        duration, binning, binning, count, readout_timeout)
    return jsonify({
        "ok": True,
        "request_id": req_id,
        "duration": duration,
        "count": count,
        "readout_timeout": readout_timeout,
    })


@app.route("/api/camera/abort", methods=["POST"])
def api_abort_exposure():
    if _cam is None:
        return jsonify({"error": "Camera not connected"}), 400
    # Signal the in-flight exposure (manual or the current scheduled frame) to
    # stop polling, and send abort directly so a long exposure is interrupted
    # immediately.  The abort PUT intentionally bypasses _device_lock — it must
    # preempt.  This stops only the current frame; use /api/schedule/abort to
    # stop a whole run.
    _expose_cancel.set()
    try:
        _cam.abort_exposure()
        with _state_lock:
            _state["camera"]["exposing"] = False
    except Exception as exc:
        logger.error("Abort exposure failed: %s", exc)
        logger.exception("Exposure abort failed")
        return jsonify({"error": "Exposure abort failed"}), 500
    return jsonify({"ok": True})


@app.route("/api/cloud")
def api_cloud():
    if _cloud is None:
        return jsonify({"enabled": False})
    return jsonify({"enabled": True, **_cloud.status})


@app.route("/api/cloud/connect", methods=["POST"])
def api_cloud_connect():
    """Re-read config and attempt anonymous registration (no account link).

    Prefer POST /api/cloud/credentials from the signed-in member app.
    """
    if _cloud is None:
        return jsonify({"ok": False, "error": "cloud communicator not running"}), 503
    import yaml
    try:
        cfg = yaml.safe_load(open("config.yaml").read()) or {}
        _cloud._config = cfg
        _cloud._url = (cfg.get("cloud") or {}).get("url", _cloud._url) or _cloud._url
    except Exception as exc:
        logger.exception("config.yaml reload failed")
        return jsonify({"ok": False, "error": "config reload failed"}), 500
    ok = _cloud._ensure_registered()
    if ok:
        return jsonify({"ok": True, "registered": True, "node_id": _cloud._node_id})
    logger.warning("Cloud registration failed: %s", _cloud.status.get("error"))
    return jsonify({"ok": False, "registered": False,
                    "error": "registration failed"}), 400


@app.route("/api/cloud/credentials", methods=["POST"])
def api_cloud_credentials():
    """Install cloud credentials from the signed-in desktop app (localhost only)."""
    if request.remote_addr not in ("127.0.0.1", "::1", "localhost"):
        return jsonify({"error": "local only"}), 403
    if _cloud is None:
        return jsonify({"ok": False, "error": "cloud communicator not running"}), 503
    body = request.get_json(force=True, silent=True) or {}
    node_id = str(body.get("node_id") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    allow_identity_change = bool(body.get("allow_identity_change"))
    if not node_id or not api_key:
        return jsonify({"ok": False, "error": "node_id and api_key required"}), 400
    try:
        _cloud.install_credentials(node_id, api_key,
                                    allow_identity_change=allow_identity_change)
    except ValueError as exc:
        logger.warning("install_credentials refused: %s", exc)
        return jsonify({"ok": False, "error": "invalid credentials request"}), 409
    except Exception:
        logger.exception("install_credentials failed")
        return jsonify({"ok": False, "error": "could not install credentials"}), 500
    return jsonify({"ok": True, "registered": True, "node_id": node_id})


@app.route("/api/cloud/identity")
def api_cloud_identity():
    """This node's existing cloud credentials, for the local member app.

    A node registers itself anonymously on first boot, so by the time its
    owner links it in the app a cloud node already exists for this computer.
    Without a way to read those credentials the app cannot prove ownership,
    so it registers a *second* node and the first is orphaned — a row nobody
    owns that never observes. Handing the identity to a local caller lets the
    app claim the existing node instead (POST /me/nodes/attach with
    node_id + api_key).

    Localhost only, matching POST /api/cloud/credentials, which is strictly
    more powerful (it can repoint this node at another identity entirely).
    Browser access is separately blocked by the cross-origin guard.
    """
    if request.remote_addr not in ("127.0.0.1", "::1", "localhost"):
        return jsonify({"error": "local only"}), 403
    if _cloud is None:
        return jsonify({"registered": False})
    node_id, api_key = _cloud.credentials()
    if not (node_id and api_key):
        # An id without a key lets the app ask the cloud to reissue one.
        return jsonify({"registered": False, "node_id": node_id}
                       if node_id else {"registered": False})
    return jsonify({"registered": True, "node_id": node_id, "api_key": api_key})


@app.route("/api/safety")
def api_safety():
    if _safety_mgr is None:
        return jsonify({"enabled": False})
    return jsonify({"enabled": True, **_safety_mgr.status()})


@app.route("/api/safety/reset", methods=["POST"])
def api_safety_reset():
    """Manually clear a latched unsafe/parked state so operations can resume."""
    if _safety_mgr is None:
        return jsonify({"error": "Safety manager not enabled"}), 400
    cleared = _safety_mgr.reset()
    logger.info("Safety state reset via API (was: %s)", cleared or "safe")
    return jsonify({"ok": True, "cleared": cleared, **_safety_mgr.status()})


@app.route("/api/image")
def api_image():
    with _last_image_lock:
        b64 = _last_image_b64
    if b64 is None:
        return jsonify({"error": "No image available"}), 404
    img_bytes = base64.b64decode(b64)
    return Response(img_bytes, content_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.route("/api/pier-cam/stream")
def pier_cam_stream():
    def generate():
        while not _pier_cam_stop.is_set():
            with _pier_cam_frame_lock:
                frame = _pier_cam_frame
            if frame:
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                       + frame + b"\r\n")
            time.sleep(0.05)

    return Response(
        stream_with_context(generate()),
        content_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/photometry", methods=["GET", "POST"])
def api_photometry():
    """Photometry status (GET) or enqueue alias (POST with path) — issue #122.

    Historically this route was GET-only, so ``POST /api/photometry`` returned
    a bare Flask 405. Operators hitting the parent path (instead of
    ``/api/photometry/enqueue``) could not start NodeAgent photometry from
    :5173 / MCP. POST with a path/fits_path aliases to enqueue; POST without
    a path returns a JSON 405 pointing at the enqueue endpoint.
    """
    if request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        raw = str(data.get("path") or data.get("fits_path") or "").strip()
        if raw:
            return api_photometry_enqueue()
        return jsonify({
            "error": "use POST /api/photometry/enqueue",
            "enqueue": "/api/photometry/enqueue",
        }), 405
    with _state_lock:
        snap = {
            "enabled":     _state["photometry"]["enabled"],
            "running":     _state["photometry"]["running"],
            "last_result": _state["photometry"]["last_result"],
            "last_rejection": _state["photometry"].get("last_rejection"),
            "last_export": _state["photometry"]["last_export"],
            "history":     list(_state["photometry"]["history"]),
            "queued":      _state["photometry"].get("queued", 0),
        }
    snap.update(_photometry_queue_report(include_items=False))
    return jsonify(snap)


def _photometry_queue_report(include_items: bool = False) -> dict:
    """Queue summary (+ optional items) and ASTAP slot state for API / MCP."""
    out: dict = {}
    try:
        out["queue"] = _phot_queue.summary()
    except Exception:
        out["queue"] = {"size": _phot_queue.qsize(), "max": _PHOT_QUEUE_MAX}
    dead = _photometry_dead_letter_list()
    out["queue"]["dead_lettered"] = len(dead)
    try:
        from src.photometry import astap_status
        out["astap"] = astap_status()
    except Exception:
        pass
    if include_items:
        now = time.time()
        items = []
        try:
            entries = _phot_queue.items()
        except Exception:
            entries = []
        for e in entries:
            job = e.get("job")
            items.append({
                "file": os.path.basename(e.get("path") or ""),
                "path": e.get("path"),
                "priority": _PHOT_PRIO_LABELS.get(e.get("priority"), e.get("priority")),
                "age_s": round(now - float(e.get("enqueued_at") or now), 1),
                "target_name": job.get("target_name") if isinstance(job, dict) else None,
            })
        out["items"] = items
        out["dead_letter"] = dead[:50]
    return out


def _queue_entry_matches(entry: dict, match: str) -> bool:
    m = str(match or "").strip().lower()
    if not m:
        return False
    job = entry.get("job")
    target = job.get("target_name") if isinstance(job, dict) else ""
    hay = " ".join([os.path.basename(entry.get("path") or ""), str(target or "")]).lower()
    return m in hay or m.replace(" ", "_") in hay


@app.route("/api/photometry/queue/prioritize", methods=["POST"])
def api_photometry_queue_prioritize():
    """Move jobs to the front: ``{"match": "SS Cyg"}`` (file name / target
    substring) or, with no match, every science job of this session (coadds
    and named-target captures still queued). Starfront 2026-09-26.
    """
    data = request.get_json(force=True, silent=True) or {}
    match = str(data.get("match") or data.get("target_name") or "").strip()
    _purge_stale_photometry_jobs("api")
    entries = _phot_queue.items()
    if match:
        seqs = {e["seq"] for e in entries if _queue_entry_matches(e, match)}
    else:
        seqs = {e["seq"] for e in entries if e["priority"] == _PHOT_PRIO_SCIENCE}
    hit = _phot_queue.prioritize(seqs) if seqs else []
    if hit:
        logger.info("Photometry queue: pinned %d job(s) to the front (match=%r)",
                    len(hit), match or None)
    _sync_phot_queue_state()
    out = {"ok": True, "match": match or None, "prioritized": len(hit),
           "files": [os.path.basename(e.get("path") or "") for e in hit][:50]}
    out.update(_photometry_queue_report(include_items=True))
    return jsonify(out)


@app.route("/api/photometry/queue", methods=["GET"])
def api_photometry_queue():
    """Photometry queue contents in processing order (Starfront 2026-09-26)."""
    return jsonify(_photometry_queue_report(include_items=True))


@app.route("/api/photometry/queue/clear", methods=["POST"])
def api_photometry_queue_clear():
    """Purge stale photometry jobs, cancel matching ones, or clear all.

    ``{}`` purges stale jobs (earlier night / queued or written more than
    ``photometry.queue_max_age_hours`` ago / FITS gone / dead-lettered);
    ``{"match": "HD 209458"}`` cancels queued jobs whose file or target
    matches; ``{"stale_only": false}`` clears everything;
    ``{"dead_letter": true}`` also forgets failure history (optionally only
    for *match*) so those frames may be queued again.
    """
    data = request.get_json(force=True, silent=True) or {}
    stale_only = data.get("stale_only", True)
    if isinstance(stale_only, str):
        stale_only = stale_only.strip().lower() not in ("0", "false", "no", "off")
    match = str(data.get("match") or "").strip()
    dead_cleared = 0
    if data.get("dead_letter"):
        dead_cleared = _clear_photometry_dead_letter(match)
    if match:
        # Targeted cancel: drop queued jobs whose file / target matches.
        seqs = {e["seq"] for e in _phot_queue.items() if _queue_entry_matches(e, match)}
        gone = _phot_queue.remove(seqs, {s_: "cancelled" for s_ in seqs}) if seqs else []
        _purge_stale_photometry_jobs("api")
    elif stale_only:
        gone = _purge_stale_photometry_jobs("api")
    else:
        gone = _phot_queue.clear()
        if gone:
            logger.warning("Photometry queue cleared via API (%d job(s))", len(gone))
            _telemetry.event("photometry_queue_cleared", severity="info",
                             detail={"removed": len(gone)})
    _sync_phot_queue_state()
    out = {"ok": True, "stale_only": bool(stale_only), "match": match or None,
           "removed": len(gone), "dead_letter_cleared": dead_cleared,
           "removed_files": [os.path.basename(e.get("path") or "") for e in gone][:50]}
    out.update(_photometry_queue_report(include_items=False))
    return jsonify(out)


@app.route("/api/photometry/enqueue", methods=["POST"])
def api_photometry_enqueue():
    """Enqueue a FITS path (typically under fits_export/) for photometry.

    Manual frames are written to fits_export/ while the Seestar watcher looks
    at MyWorks — this MCP/API path feeds them into the queue (issue #70).
    """
    data = request.get_json(force=True, silent=True) or {}
    raw = str(data.get("path") or data.get("fits_path") or "").strip()
    override = _normalize_target_override(
        data.get("target_name"), data.get("target"), data.get("object"),
    )
    override_auid = _normalize_target_override(data.get("auid"))
    # Back-compat: callers that only send auid still work via target_name slot.
    if not override and override_auid:
        override = override_auid
    if not raw:
        return jsonify({"ok": False, "error": "path is required"}), 400

    # Allow fits_export, configured watch path, and data/fits only. Clients
    # may send either an absolute path or one relative to the project root
    # (as returned by /api/fits/list, e.g. "fits_export/2026-09-08/x.fits").
    # Each root is tracked in two forms: `lex` (plain os.path.abspath — no
    # filesystem access) is what the untrusted `raw` string is sliced against
    # to derive an untrusted *relative* component, which is only ever handed
    # to safe_join() (the actual containment guard); `resolved` (realpath, so
    # symlinks are followed) is compared against safe_join()'s realpath'd
    # output afterwards, to catch a root that is itself reached via a
    # symlink. `raw` itself is never passed to realpath/relpath/join —
    # only plain string slicing — so nothing here trusts the client's
    # string as a filesystem path before safe_join has validated it.
    def _root_pair(p: str) -> tuple:
        return (os.path.abspath(p), os.path.realpath(p)) if p else ("", "")

    roots = [
        _root_pair(_fits_export_dir()),
        _root_pair("data/fits"),
    ]
    iw_path = ""
    with _state_lock:
        iw_path = str(_state.get("image_watcher", {}).get("watch_path") or "")
    if iw_path:
        roots.append(_root_pair(iw_path))

    raw_norm = raw.replace("\\", "/")
    raw_abs_str = raw_norm if raw_norm.startswith("/") else f"{os.getcwd().replace(chr(92), '/')}/{raw_norm}"

    abs_path = ""
    for lex_root, resolved_root in roots:
        if not lex_root:
            continue
        lex_root_norm = lex_root.replace("\\", "/")
        if raw_abs_str == lex_root_norm:
            rel = ""
        elif raw_abs_str.startswith(lex_root_norm + "/"):
            rel = raw_abs_str[len(lex_root_norm) + 1:]
        else:
            continue
        joined = safe_join(lex_root, rel)
        if not joined:
            continue
        candidate = os.path.realpath(joined)
        if candidate == resolved_root or candidate.startswith(resolved_root + os.sep):
            abs_path = candidate
            break

    if not abs_path:
        return jsonify({
            "ok": False,
            "error": "path must be under fits_export/, data/fits/, or the image watch path",
        }), 403
    if not os.path.isfile(abs_path):
        return jsonify({"ok": False, "error": f"file not found: {raw}"}), 404
    if not abs_path.lower().endswith((".fits", ".fit")):
        return jsonify({"ok": False, "error": "path must be a FITS file"}), 400
    # Issue #123: never enqueue a previous night's FITS as tonight's science.
    if _is_previous_night_fits(abs_path):
        night = _fits_path_night_utc(abs_path) or "unknown"
        tonight = _fits_export_night_utc()
        logger.error(
            "Refusing previous-night photometry enqueue: %s (night=%s tonight=%s) "
            "(issue #123)", abs_path, night, tonight,
        )
        return jsonify({
            "ok": False,
            "error": (
                f"refusing previous-night FITS (night={night}, tonight={tonight}); "
                "expose a new frame for tonight instead"
            ),
            "night": night,
            "tonight": tonight,
        }), 409
    enq_status = _enqueue_photometry(
        abs_path,
        target_name=override or None,
        auid=override_auid or None,
    )
    with _state_lock:
        queued = _state["photometry"].get("queued", 0)
    if isinstance(enq_status, str) and enq_status.startswith(("refused", "dropped")):
        return jsonify({
            "ok": False,
            "status": enq_status,
            "error": (
                "photometry queue full of higher-priority jobs"
                if enq_status == "dropped_full" else
                f"photometry enqueue refused ({enq_status})"
            ),
            "path": abs_path,
            "queued": queued,
        }), 409
    logger.info(
        "Photometry enqueue requested: %s (queued=%s override=%r auid=%r)",
        abs_path, queued, override or None, override_auid or None,
    )
    out = {"ok": True, "path": abs_path, "queued": queued}
    if isinstance(enq_status, str):
        out["status"] = enq_status
    if override:
        out["target_name"] = override
    if override_auid:
        out["auid"] = override_auid
    return jsonify(out)


_fits_header_cache: dict = {}  # path -> (mtime, size, object, date_obs)


_fits_header_errors: set = set()


# A network share (the Seestar's "EMMC Images" via the image watcher) can hang
# for minutes when the scope drops off Wi-Fi; /api/fits/list must not hang
# with it (issue #266). Local folders are read directly.
_FITS_SHARE_TIMEOUT_S = 3.0
_bounded_io_threads: dict = {}
#: group -> the abandoned read that marks the whole group as stalled
_bounded_io_stalled: dict = {}
_bounded_io_lock = threading.Lock()


class _BoundedRead:
    """One in-flight share read and whether a caller already gave up on it."""

    __slots__ = ("thread", "box", "abandoned")

    def __init__(self, thread, box):
        self.thread = thread
        self.box = box
        self.abandoned = False


def _bounded_io(key: str, fn, timeout_s: float, group: Optional[str] = None):
    """Run fn() on a worker thread; (result, None) or (None, reason).

    A read that a caller already gave up on is not started again, so a dead
    share costs one parked thread, not one per request. A read that is merely
    in flight for another, overlapping request is waited on (within this
    caller's timeout_s) and its result shared, not treated as stalled.

    ``key`` must name exactly what ``fn`` reads, because an in-flight read's
    result is shared with every caller using the same key. ``group`` (for
    example one share directory) only spreads a stall: while any read in the
    group that a caller gave up on is still stuck, new reads in the group are
    refused at once instead of each parking another thread.
    """
    with _bounded_io_lock:
        if group is not None:
            stalled = _bounded_io_stalled.get(group)
            if stalled is not None:
                if stalled.thread.is_alive():
                    return None, "still waiting on an earlier read"
                _bounded_io_stalled.pop(group, None)
        cur = _bounded_io_threads.get(key)
        if cur is not None and cur.thread.is_alive():
            if cur.abandoned:
                return None, "still waiting on an earlier read"
        else:
            box: dict = {}

            def _run():
                try:
                    box["result"] = fn()
                except Exception as exc:  # pragma: no cover - reported below
                    box["error"] = exc

            t = threading.Thread(target=_run, daemon=True,
                                 name=f"bounded-io:{key[:40]}")
            cur = _BoundedRead(t, box)
            _bounded_io_threads[key] = cur
            t.start()
    cur.thread.join(timeout_s)
    if cur.thread.is_alive():
        with _bounded_io_lock:
            cur.abandoned = True
            if group is not None:
                _bounded_io_stalled[group] = cur
        return None, f"did not answer within {timeout_s:.0f} s"
    with _bounded_io_lock:
        if _bounded_io_threads.get(key) is cur:
            _bounded_io_threads.pop(key, None)
    if "error" in cur.box:
        return None, str(cur.box["error"])[:200]
    return cur.box.get("result"), None


def _walk_fits_root(root: str, source: str, export_dir: str) -> list:
    found = []
    if not root or not os.path.isdir(root):
        return found
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if not name.lower().endswith((".fits", ".fit")):
                continue
            path = os.path.join(folder, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            parent = os.path.basename(folder)
            if source != "fits_export" or folder == root:
                parent = datetime.fromtimestamp(
                    stat.st_mtime, timezone.utc).strftime("%Y-%m-%d")
            found.append((stat.st_mtime, path, parent, source, stat,
                          os.path.realpath(path)))
    return found


def _fits_files_on_disk(export_dir: str, skipped: Optional[list] = None) -> list:
    """(mtime, path, date folder, source, stat) for every FITS the node holds.

    The image-watcher folder is read with a time limit; if it does not
    answer, it is left out and ``skipped`` (when given) says why.
    """
    with _state_lock:
        watch = str(_state.get("image_watcher", {}).get("watch_path") or "")
    found, seen = [], set()
    for source, root in (("fits_export", export_dir), ("data_fits", "data/fits"),
                         ("image_watcher", watch)):
        if not root:
            continue
        if source == "image_watcher":
            entries, why = _bounded_io(
                f"walk:{root}",
                lambda r=root, src=source: _walk_fits_root(r, src, export_dir),
                _FITS_SHARE_TIMEOUT_S)
            if why is not None:
                logger.warning("FITS list: skipped %s (%s): %s", source, root, why)
                if skipped is not None:
                    skipped.append({"source": source, "path": root,
                                    "reason": why})
                continue
        else:
            entries = _walk_fits_root(root, source, export_dir)
        for mtime, path, parent, src, stat, real in entries or []:
            if real in seen:
                continue
            seen.add(real)
            found.append((mtime, path, parent, src, stat))
    found.sort(key=lambda item: item[:2], reverse=True)
    return found


def _fits_header_info(path: str, stat) -> tuple:
    """OBJECT / DATE-OBS for a FITS file, cached by (mtime, size)."""
    cached = _fits_header_cache.get(path)
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2], cached[3]
    obj = date_obs = ""
    _fits_header_errors.discard(path)
    try:
        from astropy.io import fits as _fits
        with _fits.open(path, memmap=False, ignore_missing_simple=True) as hdul:
            obj      = str(hdul[0].header.get("OBJECT", ""))
            date_obs = str(hdul[0].header.get("DATE-OBS", ""))
    except Exception as exc:
        # Often a frame still being written: say so, and retry next time.
        logger.warning("Cannot read FITS header of %s: %s", path, exc)
        _fits_header_errors.add(path)
        _fits_header_cache.pop(path, None)
        return obj, date_obs
    _fits_header_cache[path] = (stat.st_mtime, stat.st_size, obj, date_obs)
    return obj, date_obs


@app.route("/api/fits/list")
def api_fits_list():
    """FITS frames on disk, newest (by file time) first.

    Covers fits_export/, data/fits/ and the image-watcher path.

    Query params: ``limit`` (default 100, max 1000), ``date`` (exact date
    folder name), ``object`` (case-insensitive substring of OBJECT). Headers
    are only opened for files that survive the cheap filters, are cached, and
    scanning stops once ``limit`` matches are found.
    """
    raw_limit = request.args.get("limit")
    limit = request.args.get("limit", default=100, type=int)
    if raw_limit is not None and (limit is None or limit < 0):
        return jsonify({"error": "limit must be a non-negative integer"}), 400
    limit = min(limit, 1000)
    date_filter = (request.args.get("date") or "").strip()
    obj_filter  = (request.args.get("object") or "").strip().lower()

    cfg        = _load_config()
    export_dir = cfg.get("photometry", {}).get("fits_export", {}).get("export_dir", "fits_export")
    files = []
    truncated = False
    skipped: list = []
    share_header_why: Optional[str] = None
    for _mtime, path, date, source, stat in (
            _fits_files_on_disk(export_dir, skipped) if limit > 0 else []):
        if date_filter and date != date_filter:
            continue
        header_skipped = False
        if source == "image_watcher":
            # A share that answered the listing can still stall on a read.
            # One failed header read ends share header work for this request,
            # so an outage costs one wait, not one per directory.
            if share_header_why is not None:
                got, why = None, share_header_why
            else:
                # Keyed by the file (and its version): an overlapping request
                # may share this read's result, so it must be the same file.
                # The directory only groups stalls.
                got, why = _bounded_io(
                    f"header:{path}:{stat.st_mtime_ns}:{stat.st_size}",
                    lambda p=path, st=stat: _fits_header_info(p, st),
                    _FITS_SHARE_TIMEOUT_S,
                    group=f"header-dir:{os.path.dirname(path)}")
            if why is not None:
                if share_header_why is None:
                    share_header_why = why
                    skipped.append({"source": source,
                                    "path": os.path.dirname(path),
                                    "reason": "header reads stopped: " + why})
                obj, date_obs, header_skipped = "", "", True
            else:
                obj, date_obs = got
        else:
            obj, date_obs = _fits_header_info(path, stat)
        unreadable = path in _fits_header_errors
        if obj_filter and obj_filter not in obj.lower():
            continue
        if len(files) >= limit:
            truncated = True
            break
        entry = {
            "filename": os.path.basename(path),
            "date":     date,
            "size_kb":  round(stat.st_size / 1024, 1),
            "object":   obj,
            "date_obs": date_obs,
            "path":     os.path.relpath(path),
            "source":   source,
        }
        if unreadable:
            entry["header_error"] = True
        if header_skipped:
            entry["header_skipped"] = True
        files.append(entry)
    out = {"files": files, "count": len(files), "truncated": truncated}
    if skipped:
        out["skipped"] = skipped
    return jsonify(out)


@app.route("/api/fits/download/<path:filename>")
def api_fits_download(filename: str):
    cfg        = _load_config()
    export_dir = cfg.get("photometry", {}).get("fits_export", {}).get("export_dir", "fits_export")
    export_abs = os.path.realpath(export_dir)
    target_abs = os.path.realpath(os.path.join(export_abs, filename))
    if not target_abs.startswith(export_abs + os.sep):
        return jsonify({"error": "Invalid path"}), 400
    if not os.path.isfile(target_abs):
        return jsonify({"error": "File not found"}), 404
    return send_from_directory(
        os.path.dirname(target_abs),
        os.path.basename(target_abs),
        as_attachment=True,
        mimetype="application/fits",
    )


@app.route("/api/aavso")
def api_aavso():
    """AAVSO export status plus early preflight for research nights.

    Exposes dry_run / credential readiness so MCP and the owner can refuse a
    research night *before* it burns clear sky (issue #65).
    """
    with _state_lock:
        snap = dict(_state["aavso"])
    try:
        snap.update(_aavso_preflight(_load_config(), cloud_connected=_cloud is not None))
    except Exception as exc:
        logger.warning("AAVSO preflight failed while serving /api/aavso: %s", exc)
        snap.setdefault("ok", False)
        snap.setdefault("problems", ["aavso.preflight_error"])
        snap.setdefault(
            "message",
            "AAVSO research blocked — could not read aavso config. Check config.yaml.",
        )
    return jsonify(snap)


def _aavso_candidate_summary(m: dict) -> dict:
    return {
        "target_name":  m.get("target_name"),
        "bjd":          m.get("bjd"),
        "magnitude":    m.get("magnitude"),
        "uncertainty":  m.get("uncertainty"),
        "quality_flag": m.get("quality_flag"),
        "filter":       m.get("filter"),
        "fits_file":    m.get("fits_file"),
    }


_AAVSO_STATUS_MESSAGES = {
    "accepted": "accepted by AAVSO WebObs",
    "rejected": "rejected by AAVSO WebObs; see the response file in the audit directory",
    "dry_run":  "dry_run: file saved, no POST",
    "audit":    "cloud owns submission; node saved audit file only",
    "skipped":  "skipped; see NodeAgent log",
    "error":    "AAVSO submission failed; see NodeAgent log",
}
_AAVSO_SKIP_MESSAGES = (
    ("quality=poor", "quality=poor, submission skipped"),
    ("duplicate suppressed",
     "duplicate suppressed: this target was already submitted within "
     "aavso.min_submit_interval_hours"),
    ("credentials not configured", "credentials not configured"),
)


def _aavso_public_result(sub: dict, audit_dir: str = "") -> dict:
    """What an API caller sees of a submit() result.

    submit() messages can embed exception text from the network or filesystem.
    That detail stays in the NodeAgent log; callers get a fixed message per
    status and booleans, never strings built from the result dict.
    """
    raw_status = str(sub.get("status") or "error")
    status = raw_status if raw_status in _AAVSO_STATUS_MESSAGES else "error"
    message = _AAVSO_STATUS_MESSAGES[status]
    if status == "skipped":
        raw = str(sub.get("message") or "")
        for prefix, text in _AAVSO_SKIP_MESSAGES:
            if raw.startswith(prefix):
                message = text
                break
    return {
        "status": status,
        "accepted": 1 if status == "accepted" else 0,
        "rejected": 1 if status == "rejected" else 0,
        "file_saved": sub.get("file_path") is not None,
        "audit_dir": audit_dir or None,
        "message": message,
    }


def _read_preview_text(sub: dict, audit_dir: str) -> Optional[str]:
    """The Extended-format file a preview saved, only if it is in audit_dir."""
    path = sub.get("file_path")
    if not path:
        return None
    try:
        real = os.path.realpath(str(path))
        root = os.path.realpath(audit_dir)
        if not real.startswith(root + os.sep):
            return None
        with open(real, encoding="utf-8") as fh:
            return fh.read(20000)
    except OSError:
        return None


def _pick_aavso_measurement(recent: list, target: str, bjd: Optional[float]) -> Optional[dict]:
    """Newest recent measurement matching *target* (substring) and *bjd*."""
    want = target.strip().lower()
    for m in reversed(recent):
        name = str(m.get("target_name") or "").lower()
        if want and want not in name and want.replace(" ", "_") not in name:
            continue
        if bjd is not None:
            try:
                if abs(float(m.get("bjd", 0.0)) - bjd) > 1e-5:
                    continue
            except (TypeError, ValueError):
                continue
        return m
    return None


@app.route("/api/aavso/submit", methods=["POST"])
def api_aavso_submit():
    """Submit (or preview) a measurement from this session to AAVSO (#295).

    Normal operation submits automatically after photometry; this is the
    explicit path for retrying after a failure, fixing config mid-night, or
    checking exactly what would be sent under the configured observer code.

    Body: {"target_name": "", "bjd": null, "dry_run": true, "confirm": false}

    * dry_run defaults to **true**: the Extended-format file is written to
      the audit directory and nothing is posted.
    * A real submit needs dry_run false and confirm true and the same
      gates as an automatic one: aavso.dry_run must be false in config.yaml
      (a request can only make things *safer*, never override it), an
      aavso.observer_code and credentials must be set, the node (not the
      cloud) must own submission, quality=poor is skipped unless
      aavso.submit_poor_quality is on, and a target already accepted inside
      aavso.min_submit_interval_hours is not sent twice.
    """
    data = request.get_json(force=True, silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    target = str(data.get("target_name") or "").strip()
    bjd_raw = data.get("bjd")
    try:
        bjd = float(bjd_raw) if bjd_raw not in (None, "", 0, 0.0) else None
        if bjd is not None and not math.isfinite(bjd):
            raise ValueError("bjd must be finite")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bjd must be a finite number"}), 400
    dry_arg = data.get("dry_run", True)
    if isinstance(dry_arg, str):
        dry_arg = dry_arg.strip().lower() not in ("0", "false", "no", "off")
    dry_run = bool(dry_arg)
    confirm = data.get("confirm", False)
    if isinstance(confirm, str):
        confirm = confirm.strip().lower() in ("1", "true", "yes", "on")
    confirm = bool(confirm)

    cfg = _load_config()
    aavso_cfg = cfg.get("aavso") or {}
    observer_code = str(aavso_cfg.get("observer_code") or "").upper().strip()
    if not observer_code:
        return jsonify({
            "ok": False, "error": "aavso.observer_code is not set in config.yaml",
            "problems": ["aavso.observer_code"],
        }), 400

    with _state_lock:
        recent = [dict(m) for m in _state["photometry"].get("recent_results", [])]
    measurement = _pick_aavso_measurement(recent, target, bjd)
    local_only = bool(measurement.pop("_local_only", False)) if measurement else False
    if measurement is None:
        return jsonify({
            "ok": False, "observer_code": observer_code,
            "error": "no matching photometry measurement from this NodeAgent session",
            "candidates": [_aavso_candidate_summary(m) for m in reversed(recent)],
        }), 404

    if dry_run:
        # Previews go to their own directory so they can never replace the
        # audit record or text of a real (accepted) submission.
        preview_cfg = dict(cfg)
        preview_cfg["aavso"] = dict(
            aavso_cfg, dry_run=True,
            # One directory per request, so two concurrent previews of the same
            # target and BJD can never return each other's file text.
            audit_dir=str(pathlib.Path(str(aavso_cfg.get("audit_dir") or "aavso_submissions"))
                          / "previews" / uuid.uuid4().hex))
        sub = _aavso_submit(measurement, preview_cfg)
        return jsonify({
            "ok": sub.get("status") == "dry_run",
            "dry_run": True, "submitted": False,
            "observer_code": observer_code,
            "measurement": _aavso_candidate_summary(measurement),
            "submission": _aavso_public_result(sub, preview_cfg["aavso"]["audit_dir"]),
            "file_text": _read_preview_text(sub, preview_cfg["aavso"]["audit_dir"]),
        })

    # ── real submission: every gate must hold ──
    if not confirm:
        return jsonify({
            "ok": False, "submitted": False, "observer_code": observer_code,
            "error": "a real AAVSO submission needs confirm=true",
            "measurement": _aavso_candidate_summary(measurement),
        }), 400
    if local_only:
        return jsonify({
            "ok": False, "submitted": False, "observer_code": observer_code,
            "error": "this measurement came from a rehearsal frame and can "
                     "only be previewed, never submitted",
            "problems": ["rehearsal frame (local files only)"],
        }), 409
    # Gates are checked under the same lock as the POST, against a freshly
    # loaded config, so a dry_run switched on while this waited behind an
    # automatic submission still wins.
    with _aavso_submit_lock:
        cfg = _load_config()
        observer_code = str((cfg.get("aavso") or {}).get("observer_code") or "").upper().strip()
        pf = _aavso_preflight(cfg, cloud_connected=_cloud is not None)
        if not observer_code:
            return jsonify({
                "ok": False, "submitted": False,
                "error": "aavso.observer_code is not set in config.yaml",
                "problems": ["aavso.observer_code"],
            }), 400
        if pf.get("ok") and not pf.get("submit_from_node"):
            return jsonify({
                "ok": False, "submitted": False, "observer_code": observer_code,
                "error": "the cloud owns AAVSO submission for this node "
                         "(aavso.submit_from_node is false); nothing was posted",
                "problems": ["aavso.submit_from_node: false"],
            }), 409
        if not pf.get("ok") or pf.get("dry_run"):
            return jsonify({
                "ok": False, "submitted": False, "observer_code": observer_code,
                "error": pf.get("message") or "AAVSO preflight failed",
                "problems": pf.get("problems") or ["aavso.dry_run: true"],
            }), 409
        # Same snapshot as the preflight and the reported observer_code: the
        # lock is already held, so no second reload.
        sub = _maybe_aavso_submit_locked(measurement, cfg)
        with _state_lock:
            _state["aavso"]["last_submission"] = sub
    logger.info("Manual AAVSO submission: %s status=%s accepted=%d rejected=%d — %s",
                measurement.get("target_name"), sub["status"], sub["accepted"],
                sub["rejected"], sub["message"])
    return jsonify({
        "ok": sub["status"] == "accepted",
        "dry_run": False, "submitted": sub["status"] == "accepted",
        "observer_code": observer_code,
        "measurement": _aavso_candidate_summary(measurement),
        "submission": _aavso_public_result(sub),
    })


@app.route("/api/config", methods=["GET"])
def api_config_get():
    try:
        with open("config.yaml") as fh:
            text = redact_text(fh.read())
    except FileNotFoundError:
        text = ""
    except yaml.YAMLError:
        # Secrets can't be located in a broken file, so don't return any of it.
        return jsonify({"error": "config.yaml is not valid YAML"}), 500
    return text, 200, {"Content-Type": "text/plain; charset=utf-8"}


def _stored_config() -> dict:
    """config.yaml exactly as saved, without _load_config()'s enrichment."""
    try:
        with open("config.yaml") as fh:
            cfg = yaml.safe_load(fh)
    except FileNotFoundError:
        return {}
    return cfg if isinstance(cfg, dict) else {}


@app.route("/api/config", methods=["POST"])
def api_config_post():
    """Save node config.

    Full YAML replace is allowed for text/yaml (dashboard editor).  JSON
    bodies are treated as *patches* and deep-merged — posting
    ``{"alpaca":{"default_server":{"address":"..."}}}`` used to pass
    ``yaml.safe_load`` (JSON is valid YAML) and overwrite the whole file
    with a one-line JSON blob (Starfront 2026-09-01).
    """
    ctype = (request.content_type or "").lower()
    raw = request.get_data(as_text=True)

    if "application/json" in ctype:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "JSON config patch must be an object"}), 400
        try:
            from src.config_patch import apply_config_patch
            apply_config_patch(data)
        except Exception as exc:
            logger.exception("JSON config patch failed")
            return jsonify({"error": "Could not save configuration"}), 500
        logger.info("config.yaml patched via JSON POST: %s", list(data.keys()))
        return jsonify({"ok": True, "mode": "patch"})

    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        logger.warning("config.yaml POST rejected — invalid YAML: %s", exc)
        return jsonify({"error": "invalid YAML — configuration was not saved"}), 400
    if not isinstance(parsed, dict):
        return jsonify({"error": "config.yaml root must be a mapping"}), 400
    # Guardrail: refuse a "full replace" that drops existing top-level
    # sections. curl -d '{"alpaca":...}' without application/json is valid
    # YAML (JSON is YAML) and used to wipe cloud/devices/safety even when
    # the patch *contains* alpaca.
    try:
        current = _load_config()
    except Exception:
        current = {}
    keep = ("alpaca", "cloud", "devices", "safety", "observatory",
            "photometry", "image_watcher", "storage")
    missing = [k for k in keep if k in current and k not in parsed]
    if current and missing:
        return jsonify({
            "error": "refusing to overwrite config.yaml — body is missing "
                     "top-level keys %s (did you mean a JSON patch "
                     "with Content-Type: application/json?)" % missing
        }), 400
    try:
        atomic_write_text("config.yaml", restore_text(raw, _stored_config()))
    except (OSError, yaml.YAMLError):
        logger.exception("Writing config.yaml failed")
        return jsonify({"error": "Could not save configuration"}), 500
    logger.info("config.yaml updated via dashboard")
    return jsonify({"ok": True, "mode": "replace"})


@app.route("/api/config/parsed", methods=["GET"])
def api_config_parsed_get():
    return jsonify(redact(_load_config()))


@app.route("/api/config/parsed", methods=["POST"])
def api_config_parsed_post():
    data = request.get_json(force=True)
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400
    try:
        data = restore(data, _stored_config())
        raw = yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
        atomic_write_text("config.yaml", raw)
    except Exception as exc:
        logger.exception("Writing parsed configuration failed")
        return jsonify({"error": "Could not save configuration"}), 500
    logger.info("config.yaml updated via dashboard (form)")
    return jsonify({"ok": True})


@app.route("/api/safety/horizon-mask", methods=["GET"])
def api_horizon_mask_get():
    cfg  = _load_config()
    mask = cfg.get("safety", {}).get("horizon_mask", [])
    return jsonify({"polygon": mask or []})


@app.route("/api/safety/horizon-mask", methods=["POST"])
def api_horizon_mask_post():
    data = request.get_json(force=True) or {}
    polygon = data.get("polygon", [])
    for pt in polygon:
        if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
            return jsonify({"error": "Each point must be [alt, az]"}), 400
        alt, az = float(pt[0]), float(pt[1])
        if not (0.0 <= alt <= 90.0):
            return jsonify({"error": f"Altitude must be 0-90: {alt}"}), 400
        if not (0.0 <= az < 360.0):
            return jsonify({"error": f"Azimuth must be 0-360: {az}"}), 400
    cfg = _load_config()
    if "safety" not in cfg or cfg["safety"] is None:
        cfg["safety"] = {}
    if polygon:
        cfg["safety"]["horizon_mask"] = [[float(p[0]), float(p[1])] for p in polygon]
    else:
        cfg["safety"].pop("horizon_mask", None)
    (cfg.get("observatory") or {}).pop("horizon_scan_needed", None)
    try:
        atomic_write_text("config.yaml", yaml.dump(
            cfg, default_flow_style=False, sort_keys=False, allow_unicode=True))
    except OSError as exc:
        logger.exception("Writing horizon mask failed")
        return jsonify({"error": "Could not save horizon mask"}), 500
    if _safety_mgr is not None:
        _safety_mgr.set_horizon_mask(cfg["safety"].get("horizon_mask", []))
    logger.info("Horizon mask updated in config.yaml: %d vertices", len(polygon))
    return jsonify({"ok": True})


@app.route("/api/safety/horizon-scan", methods=["POST"])
def api_horizon_scan_start():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    if _cam is None:
        return jsonify({"error": "Camera not connected"}), 400
    with _scan_lock:
        if _scan_state["running"]:
            return jsonify({"error": "Scan already running"}), 409
    with _stack_lock:
        if _stack_state.get("running"):
            return jsonify({"error": "Live stacking in progress — stop it "
                                     "before a horizon scan"}), 409

    data        = request.get_json(force=True) or {}
    floor_alt   = max(5.0,  min(45.0, float(data.get("floor_alt",   25.0))))
    start_alt   = max(30.0, min(85.0, float(data.get("start_alt",   60.0))))
    step_deg    = max(2.0,  min(15.0, float(data.get("step",         5.0))))
    exposure_s  = max(1.0,  min(60.0, float(data.get("exposure",     5.0))))
    star_thresh = max(1,    min(100,  int(  data.get("star_threshold", 5))))
    settle_s    = max(0.0,  min(15.0, float(data.get("settle",        2.0))))

    if start_alt <= floor_alt:
        return jsonify({"error": "start_alt must be greater than floor_alt"}), 400

    t = threading.Thread(
        target=_run_horizon_scan,
        args=(floor_alt, start_alt, step_deg, exposure_s, star_thresh, settle_s),
        daemon=True,
        name="horizon-scan",
    )
    t.start()
    logger.info(
        "Horizon scan started (floor=%.1f start=%.1f step=%.1f exp=%.1fs thresh=%d settle=%.1fs)",
        floor_alt, start_alt, step_deg, exposure_s, star_thresh, settle_s,
    )
    return jsonify({"ok": True})


@app.route("/api/safety/horizon-scan", methods=["DELETE"])
def api_horizon_scan_cancel():
    with _scan_lock:
        if not _scan_state["running"]:
            return jsonify({"ok": True, "message": "No scan running"})
        _scan_state["cancelled"] = True
    logger.info("Horizon scan cancellation requested")
    return jsonify({"ok": True})


@app.route("/api/safety/horizon-scan/status", methods=["GET"])
def api_horizon_scan_status():
    with _scan_lock:
        return jsonify(dict(_scan_state))


# ── Autofocus ─────────────────────────────────────────────────────────────────

@app.route("/api/focus/auto", methods=["POST"])
def api_autofocus_start():
    if _foc is None:
        with _state_lock:
            reason = _state["focuser"]["error"]
        return jsonify({"error": reason or "Focuser not connected — connect to "
                                           "the telescope first"}), 400
    if _cam is None:
        return jsonify({"error": "Camera not connected — autofocus needs it to "
                                 "measure star sharpness"}), 400
    with _focus_lock:
        if _focus_state["running"]:
            return jsonify({"error": "Autofocus already running"}), 409
    with _stack_lock:
        if _stack_state.get("running"):
            # Autofocus holds the camera for its whole sweep; a stack started
            # first would sit at 0/N behind it (issue #294).
            return jsonify({"error": "Live stacking in progress — stop it "
                                     "before autofocus"}), 409
    with _scan_lock:
        if _scan_state["running"]:
            return jsonify({"error": "Horizon scan in progress — wait for it to finish"}), 409
    with _sched_lock:
        if _sched_state.get("running"):
            return jsonify({"error": "Schedule running — abort it before autofocus"}), 409
    if not _preview_commands_allowed():
        return jsonify({"error": "Science capture active — refusing autofocus/"
                                 "preview frames (issue #116)"}), 409

    data = request.get_json(force=True) or {}
    cfg  = _load_config().get("autofocus", {}) or {}

    def _num(key, default, cast):
        val = data.get(key, cfg.get(key, default))
        try:
            return cast(val)
        except (TypeError, ValueError):
            return cast(default)

    exposure_s     = _num("exposure_s", 2.0, float)
    step_size      = _num("step_size", 50, int)
    steps_per_side = _num("steps_per_side", 5, int)
    settle_s       = _num("settle_s", 1.0, float)
    samples        = _num("samples_per_point", 1, int)
    min_pos = cfg.get("min_position", data.get("min_position"))
    max_pos = cfg.get("max_position", data.get("max_position"))
    min_pos = int(min_pos) if min_pos is not None else None
    max_pos = int(max_pos) if max_pos is not None else None

    # Reserve the run at admission so a second start cannot race this one
    # and attach its result or restore outcome to the wrong run.
    with _focus_lock:
        if _focus_state["running"]:
            return jsonify({"error": "Autofocus already running"}), 409
        run_id = int(_focus_state.get("run_id") or 0) + 1
        # Initialise all per-run state here, at admission, so a cancel that
        # arrives before the worker starts is kept for this run.
        _focus_state.update({
            "run_id": run_id, "running": True, "cancelled": False,
            "samples": [], "current": 0, "total": 0, "result": None,
            "error": None, "focuser_restored": None, "restore_error": None,
        })
        # Lock order everywhere here: _focus_lock, then _state_lock.
        with _state_lock:
            _state["focuser"]["autofocus_running"] = True
    t = threading.Thread(
        target=_run_autofocus_bg,
        args=(exposure_s, step_size, steps_per_side, settle_s, samples, min_pos, max_pos),
        kwargs={"run_id": run_id},
        daemon=True,
        name="autofocus",
    )
    try:
        t.start()
    except Exception:
        # Ownership check and both flag clears happen under _focus_lock, so a
        # newer run admitted meanwhile keeps its polling flag.
        with _focus_lock:
            if _focus_state.get("run_id") == run_id:
                _focus_state["running"] = False
                with _state_lock:
                    _state["focuser"]["autofocus_running"] = False
        raise
    logger.info(
        "Autofocus started (exp=%.1fs step=%d ±%d settle=%.1fs samples=%d)",
        exposure_s, step_size, steps_per_side, settle_s, samples,
    )
    return jsonify({"ok": True})


@app.route("/api/focus/auto", methods=["DELETE"])
def api_autofocus_cancel():
    with _focus_lock:
        if not _focus_state["running"]:
            return jsonify({"ok": True, "message": "No autofocus running"})
        _focus_state["cancelled"] = True
    logger.info("Autofocus cancellation requested")
    return jsonify({"ok": True})


@app.route("/api/focus/auto/status", methods=["GET"])
def api_autofocus_status():
    with _focus_lock:
        return jsonify(dict(_focus_state))


@app.route("/api/focus/position", methods=["GET"])
def api_focus_position():
    """Where the focuser is now, and where the last autofocus started."""
    with _focus_lock:
        start_pos = _focus_state.get("start_position")
        af_running = bool(_focus_state.get("running"))
        restored = _focus_state.get("focuser_restored")
        restore_error = _focus_state.get("restore_error")
    if _foc is None:
        return jsonify({"connected": False, "position": None,
                        "autofocus_start_position": start_pos,
                        "autofocus_running": af_running})
    try:
        position = int(_foc.position())
        moving = bool(_foc.is_moving())
    except Exception as exc:
        logger.warning("Could not read the focuser: %s", exc)
        return jsonify({"connected": True, "position": None,
                        "error": "Could not read the focuser — see the node log",
                        "autofocus_start_position": start_pos,
                        "autofocus_running": af_running}), 502
    return jsonify({"connected": True, "position": position, "moving": moving,
                    "autofocus_start_position": start_pos,
                    "autofocus_running": af_running,
                    "last_autofocus_restored": restored,
                    "last_autofocus_restore_error": restore_error})


def _focus_move_refusal() -> Optional[str]:
    """Why a manual focuser move must not run now, or None."""
    with _focus_lock:
        if _focus_state["running"]:
            return "Autofocus running — cancel it first"
    with _sched_lock:
        if _sched_state.get("running"):
            return "Schedule running — abort it first"
    if not _preview_commands_allowed():
        return "Science capture active — refusing to move the focuser mid-exposure"
    return None


@app.route("/api/focus/move", methods=["POST"])
def api_focus_move():
    """Move the focuser to an absolute position, or back to where the last
    autofocus started (restore=true) — the recovery path after a cancelled or
    failed sweep (issue #292)."""
    if _foc is None:
        with _state_lock:
            reason = _state["focuser"]["error"]
        return jsonify({"error": reason or "Focuser not connected"}), 400
    refusal = _focus_move_refusal()
    if refusal:
        return jsonify({"error": refusal}), 409
    with _focus_lock:
        start_pos = _focus_state.get("start_position")

    data = request.get_json(force=True, silent=True) or {}
    if data.get("restore"):
        if start_pos is None:
            return jsonify({"error": "No autofocus start position recorded — "
                                     "pass an explicit position"}), 400
        target = int(start_pos)
    else:
        try:
            target = int(data["position"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Provide an integer 'position', or "
                                     "restore=true"}), 400
    cfg = _load_config().get("autofocus", {}) or {}
    lo, hi = cfg.get("min_position"), cfg.get("max_position")
    if target < 0 or (lo is not None and target < int(lo)) or \
            (hi is not None and target > int(hi)):
        return jsonify({"error": f"Position {target} is outside the focuser's "
                                 f"allowed travel"}), 400

    if not _device_lock.acquire(timeout=5.0):
        return jsonify({"error": "Devices busy — try again shortly"}), 409
    try:
        # Re-check under the device lock: a schedule, autofocus or science
        # capture may have started while this request waited for it, and the
        # capture workers release the lock between frames. Holding the lock
        # through the move keeps them from taking a frame mid-move.
        refusal = _focus_move_refusal()
        if refusal:
            return jsonify({"error": refusal}), 409
        _foc.move(target)
        readback = int(_foc.position())
    except Exception as exc:
        logger.error("Focuser move to %d failed: %s", target, exc)
        return jsonify({"error": "Focuser move failed — see the node log",
                        "requested": target}), 502
    finally:
        _device_lock.release()
    with _state_lock:
        _state["focuser"]["position"] = readback
    if data.get("restore") and readback == target:
        with _focus_lock:
            if not _focus_state["running"]:
                _focus_state["focuser_restored"] = True
                _focus_state["restore_error"] = None
    logger.info("Focuser moved to %d (requested %d)", readback, target)
    return jsonify({"ok": readback == target, "position": readback,
                    "requested": target})


# ── Auto-centering (plate-solve goto refinement) ──────────────────────────────

@app.route("/api/center/run", methods=["POST"])
def api_center_start():
    if _tel is None:
        return jsonify({"error": "Telescope not connected"}), 400
    if _cam is None:
        return jsonify({"error": "Camera not connected — needed to plate-solve"}), 400
    with _center_lock:
        if _center_state["running"]:
            return jsonify({"error": "Auto-centering already running"}), 409
    with _scan_lock:
        if _scan_state["running"]:
            return jsonify({"error": "Horizon scan in progress"}), 409
    with _focus_lock:
        if _focus_state["running"]:
            return jsonify({"error": "Autofocus in progress"}), 409
    with _sched_lock:
        if _sched_state.get("running"):
            return jsonify({"error": "Schedule running — abort it first"}), 409
    if not _preview_commands_allowed():
        return jsonify({"error": "Science capture active — refusing centering/"
                                 "preview exposures (issue #116)"}), 409

    data = request.get_json(force=True) or {}
    # RA accepted in hours (UI/catalog convention); Dec in degrees.
    try:
        ra_h    = float(data["ra"])
        dec_deg = float(data["dec"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Provide target 'ra' (hours) and 'dec' (degrees)"}), 400
    if not (0.0 <= ra_h < 24.0):
        return jsonify({"error": "RA must be in range [0, 24)"}), 400
    if not (-90.0 <= dec_deg <= 90.0):
        return jsonify({"error": "Dec must be in range [-90, 90]"}), 400

    # Reuse the shared safety + horizon-mask gate before commanding any motion.
    force = bool(data.get("force", False))
    rejection = _slew_rejection(ra_h, dec_deg)
    if rejection is not None and not force:
        logger.warning("Auto-centering rejected — %s", rejection)
        return jsonify({"error": f"Auto-centering rejected — {rejection}",
                        "blocked": True}), 403

    cfg = _load_config().get("centering", {}) or {}

    def _num(key, default, cast):
        try:
            return cast(data.get(key, cfg.get(key, default)))
        except (TypeError, ValueError):
            return cast(default)

    exposure_s = _num("exposure_s", 3.0, float)
    tolerance  = _num("tolerance_arcmin", 3.0, float)
    max_iter   = _num("max_iterations", 4, int)
    settle_s   = _num("settle_s", 2.0, float)

    with _center_lock:
        # Checked again under _center_lock: /api/camera/expose sets its latch
        # under the same lock, so an expose and a centering can't both start.
        with _state_lock:
            manual_exposing = bool(_state["camera"].get("exposing"))
        run_id = None if manual_exposing else _claim_center_run(ra_h * 15.0, dec_deg)
    if manual_exposing:
        return jsonify({"error": "Science capture active — refusing centering/"
                                 "preview exposures (issue #116)"}), 409
    if run_id is None:
        return jsonify({"error": "Auto-centering already running"}), 409
    t = threading.Thread(
        target=_run_centering_bg,
        args=(ra_h * 15.0, dec_deg, exposure_s, tolerance, max_iter, settle_s),
        kwargs={"claimed_run_id": run_id},
        daemon=True,
        name="auto-center",
    )
    try:
        t.start()
    except Exception as exc:
        with _center_lock:
            _center_state.update({"running": False,
                                  "error": f"Auto-centering could not start: {exc}"})
        logger.error("Auto-centering could not start: %s", exc)
        return jsonify({"error": "Auto-centering could not start"}), 500
    logger.info(
        "Auto-centering started → RA=%.4f h Dec=%.4f° (tol=%.1f′ max_iter=%d exp=%.1fs)",
        ra_h, dec_deg, tolerance, max_iter, exposure_s,
    )
    return jsonify({"ok": True, "run_id": run_id})


# How long DELETE /api/center/run waits for the run to stop before answering.
_CENTER_CANCEL_WAIT_S = 8.0


@app.route("/api/center/run", methods=["DELETE"])
def api_center_cancel():
    """Cancel centering, stop its slew, and stop its retry frame (#275).

    The run polls the cancel while the mount moves and sends AbortSlew, so
    the mount no longer finishes the trip to the run's target. The answer
    waits briefly for the run to end and says whether it did, so ``ok`` with
    ``stopped: false`` is not read as "the mount has stopped".
    """
    # Also stops the one retry exposure an automatic recenter takes after the
    # centering itself has finished, which no centering flag covers.
    _recenter_retry_cancel.set()
    with _center_lock:
        if not _center_state["running"]:
            last_ms = _center_state.get("mount_stopped")
            if (_center_state.get("run_id") and _center_state.get("cancelled")
                    and last_ms is not True):
                # A repeat cancel after a stop that was never confirmed must
                # not turn into "stopped" (#275).
                return jsonify({
                    "ok": True, "stopped": False, "mount_stopped": last_ms,
                    "message": ("No auto-centering running, but the last "
                                "cancelled run did not confirm the mount "
                                "stopped. Check the mount before sending "
                                "another command."),
                })
            return jsonify({"ok": True, "stopped": True,
                            "message": "No auto-centering running"})
        _center_state["cancelled"] = True
        _center_state["state"] = "cancelling"
        run_id = _center_state.get("run_id")
    logger.info("Auto-centering cancellation requested")
    deadline = time.monotonic() + _CENTER_CANCEL_WAIT_S
    while time.monotonic() < deadline:
        with _center_lock:
            ended = (_center_state.get("run_id") != run_id
                     or not _center_state["running"])
            mount_stopped = (_center_state.get("mount_stopped")
                             if _center_state.get("run_id") == run_id else None)
        if ended:
            # "stopped" means the mount itself reported it stopped, not only
            # that the run's thread exited (#275).
            if mount_stopped is True:
                return jsonify({"ok": True, "stopped": True, "mount_stopped": True,
                                "message": "Auto-centering stopped and the mount is still"})
            if mount_stopped is False:
                msg = ("Auto-centering ended, but the mount did not confirm it "
                       "stopped (AbortSlew failed or it still reports Slewing). "
                       "Check the mount before sending another command.")
            else:
                msg = ("Auto-centering ended, but the mount could not report "
                       "whether it is still moving. Check it before sending "
                       "another command.")
            return jsonify({"ok": True, "stopped": False,
                            "mount_stopped": mount_stopped, "message": msg})
        time.sleep(0.2)
    with _center_lock:
        phase = _center_state.get("phase") or "running"
    return jsonify({
        "ok": True, "stopped": False, "phase": phase,
        "message": (f"Cancel requested; the run is still stopping ({phase}). "
                    "Check node_center_status before moving the mount."),
    })


@app.route("/api/center/status", methods=["GET"])
def api_center_status():
    with _center_lock:
        out = dict(_center_state)
    # One field to read instead of cancelled + running (#275): a cancelled run
    # that has not unwound yet is "cancelling", not both cancelled and running.
    if out.get("running"):
        out["state"] = "cancelling" if out.get("cancelled") else "running"
    elif out.get("run_id"):
        out["state"] = "done"
    else:
        out["state"] = "idle"
    out.pop("stall_reason", None)
    return jsonify(out)


# ── Live stacking ─────────────────────────────────────────────────────────────

def _export_live_stack_science(
    stacker,
    *,
    target_name: str | None = None,
    enqueue: bool = True,
    header_cards: dict | None = None,
):
    """Write the live coadd under fits_export/ and optionally enqueue photometry.

    Issue #132: preview-only stacks could not feed AAVSO SNR gates for faint
    targets (SS Cyg). This is the supported science coadd path.
    """
    if stacker is None or not getattr(stacker, "frames_stacked", 0):
        return None
    export_dir = os.path.realpath(_fits_export_dir())
    date_dir = pathlib.Path(export_dir) / _fits_export_night_utc()
    date_dir.mkdir(parents=True, exist_ok=True)
    safe_tgt = "".join(
        c if c.isalnum() or c in "-_." else "_"
        for c in (target_name or "stack")
    )[:40] or "stack"
    fname = (
        f"{safe_tgt}_coadd{int(stacker.frames_stacked):02d}_"
        f"{uuid.uuid4().hex[:8]}.fits"
    )
    out_path = str(date_dir / fname)
    # Confine coadd writes under fits_export (CodeQL py/path-injection on #132).
    out_real = os.path.realpath(out_path)
    if out_real != export_dir and not out_real.startswith(export_dir + os.sep):
        logger.error("Coadd export path escaped fits_export dir: %s", out_path)
        return None
    cards = dict(header_cards or {})
    # The filter the subs were shot through, not whatever is selected now.
    _flt = getattr(stacker, "filter_name", None)
    if _flt:
        cards.setdefault("FILTER", _flt[:68])
    from src.telescope_specs import camera_number
    full_scale = camera_number(_cam, "maxadu")
    if full_scale:
        cards.setdefault("SATURATE", full_scale)
    if target_name:
        cards.setdefault("OBJECT", str(target_name)[:68])
    # The field the subs were taken of (issue #260), which the stack recorded
    # when it started; a goto sent since then (an interrupt's, say) is not it.
    # The sky target, not the mount's offset-corrected coordinates.
    # A stack that recorded its field (even as "none": an unverified
    # centering goto) is not given another goto's coordinates at export.
    if hasattr(stacker, "sky_ra_h"):
        cmd_ra = getattr(stacker, "sky_ra_h", None)
        cmd_dec = getattr(stacker, "sky_dec", None)
    else:
        cmd_ra, cmd_dec = _commanded_sky_radec()
    if cmd_ra is not None and cmd_dec is not None:
        cards.setdefault("RA", round(float(cmd_ra) * 15.0, 6))
        cards.setdefault("DEC", round(float(cmd_dec), 6))
    if _rehearsal_active():
        cards.setdefault(REHEARSAL_FITS_KEY, True)
    ok = stacker.write_fits(str(date_dir), fname, header_cards=cards)
    if not ok:
        return None
    if enqueue:
        try:
            _enqueue_photometry(
                out_path,
                target_name=target_name or None,
                ra_deg=(float(cmd_ra) * 15.0) if cmd_ra is not None else None,
                dec_deg=float(cmd_dec) if cmd_dec is not None else None,
            )
        except Exception as exc:
            logger.warning("Coadd photometry enqueue failed: %s", exc)
    logger.info("Science coadd exported: %s (enqueue=%s)", out_path, enqueue)
    return out_path



@app.route("/api/stack/start", methods=["POST"])
def api_stack_start():
    if _cam is None:
        return jsonify({"error": "Camera not connected"}), 400
    with _stack_lock:
        if _stack_state["running"]:
            return jsonify({"error": "Live stacking already running"}), 409
    with _focus_lock:
        if _focus_state["running"]:
            return jsonify({"error": "Autofocus in progress"}), 409
    with _center_lock:
        if _center_state["running"]:
            return jsonify({"error": "Auto-centering in progress"}), 409
    with _sched_lock:
        if _sched_state.get("running"):
            return jsonify({"error": "Schedule running — abort it first"}), 409
    if not _preview_commands_allowed():
        # Live stacking is NodeAgent's preview-capture path. The Seestar
        # firmware/app SET_PREVIEW_PAGE command is external, but we must not
        # start our own preview frames while a science expose owns the camera.
        return jsonify({"error": "Science capture active — refusing live-stack "
                                 "preview captures (issue #116)"}), 409

    data = request.get_json(force=True) or {}
    cfg  = _load_config().get("stacking", {}) or {}

    def _num(key, default, cast):
        try:
            return cast(data.get(key, cfg.get(key, default)))
        except (TypeError, ValueError):
            return cast(default)

    n_frames      = max(1, _num("frames", 20, int))
    exposure_s    = _num("exposure_s", 10.0, float)
    preview_every = max(1, _num("preview_every", 1, int))
    # Default True: AAVSO coadd path needs fits_export (issue #132). Explicit
    # false / science_export:false still disables. Starfront 2026-09-20:
    # export_science:false + export_path:null blocked faint SS Cyg SNR.
    export_science = bool(data.get(
        "export_science",
        data.get("science_export", cfg.get("export_science", True)),
    ))
    # Named science target implies coadd export unless explicitly disabled.
    if (
        "export_science" not in data
        and "science_export" not in data
        and (data.get("target_name") or data.get("target") or data.get("object"))
    ):
        export_science = True
    enqueue_phot = bool(data.get("enqueue_photometry", True))
    target_name = (
        data.get("target_name") or data.get("target") or data.get("object")
        or None
    )
    if target_name is not None:
        target_name = str(target_name).strip() or None

    t = threading.Thread(
        target=_run_stacking_bg,
        args=(n_frames, exposure_s, preview_every),
        kwargs={
            "export_science": export_science,
            "target_name": target_name,
            "enqueue_photometry": enqueue_phot,
        },
        daemon=True,
        name="live-stack",
    )
    t.start()
    logger.info(
        "Live stacking started — %d × %.1fs frames (export_science=%s target=%s)",
        n_frames, exposure_s, export_science, target_name,
    )
    return jsonify({
        "ok": True,
        "export_science": export_science,
        "target_name": target_name,
    })


@app.route("/api/stack/start", methods=["DELETE"])
def api_stack_stop():
    with _stack_lock:
        if not _stack_state["running"]:
            return jsonify({"ok": True, "message": "No live stacking running"})
        _stack_state["cancelled"] = True
    logger.info("Live stacking stop requested")
    return jsonify({"ok": True})


@app.route("/api/stack/export", methods=["POST"])
def api_stack_export():
    """Export the current live coadd to fits_export + optional photometry enqueue.

    Issue #132 — science path for √N SNR on faint targets (SS Cyg). Body:
      { "target_name": "SS Cyg", "enqueue_photometry": true }
    """
    data = request.get_json(force=True) or {}
    enqueue = bool(data.get("enqueue_photometry", True))
    target_name = (
        data.get("target_name") or data.get("target") or data.get("object")
    )
    if target_name is not None:
        target_name = str(target_name).strip() or None
    with _stack_lock:
        stacker = _stacker
        running = bool(_stack_state.get("running"))
        stacked = int(_stack_state.get("frames_stacked") or 0)
    if stacker is None or stacked < 1:
        return jsonify({"error": "No stacked frames to export"}), 409
    if running:
        return jsonify({
            "error": "Stack still running — wait until finished or stop first",
        }), 409
    path_out = _export_live_stack_science(
        stacker, target_name=target_name, enqueue=enqueue,
    )
    if not path_out:
        return jsonify({"error": "Failed to write coadd FITS"}), 500
    with _stack_lock:
        _stack_state["export_path"] = path_out
    return jsonify({
        "ok": True,
        "path": path_out,
        "frames_stacked": stacked,
        "snr_gain": round(stacker.snr_gain(), 2),
        "enqueued": enqueue,
        "target_name": target_name,
    })


@app.route("/api/imaging/targets", methods=["GET"])
def api_imaging_targets():
    """Objects worth imaging, best first. ?search=&limit=&reachable=1

    Shares _IMAGING_TYPES and _imaging_rank with the automatic handover, so a
    suggested target and a chosen one are drawn from the same set. Filtering
    client-side instead would drift: the browse list would start offering dark
    nebulae the telescope itself would never pick.
    """
    search = (request.args.get("search") or "").strip().lower()
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 200))
    except (TypeError, ValueError):
        limit = 20
    reachable_only = request.args.get("reachable") in ("1", "true", "yes")

    items = [o for o in _dso_catalog if str(o.get("type") or "") in _IMAGING_TYPES]
    if search:
        items = [o for o in items
                 if search in str(o.get("id", "")).lower()
                 or search in str(o.get("name", "")).lower()]
    items = sorted(items, key=_imaging_rank)

    if reachable_only:
        out = []
        for obj in items:
            if len(out) >= limit:
                break
            try:
                if _slew_rejection(float(obj["ra"]), float(obj["dec"])) is None:
                    out.append(obj)
            except (TypeError, ValueError, KeyError):
                continue
        return jsonify({"targets": out, "total": len(items),
                        "reachable_only": True})

    return jsonify({"targets": items[:limit], "total": len(items),
                    "reachable_only": False})


def _keep_registered_loop() -> None:
    """Keep the telescope present in Claude Desktop's config.

    Claude Desktop stores its own settings in that file and rewrites it from
    memory, so an entry added while it is running is dropped again the next
    time it saves. The first real install hit exactly that: the tools were
    registered, Claude overwrote the file, and the member asked to connect
    their telescope and got generic advice from an assistant that had no tools.

    Checking from here costs nothing -- the agent is already running all night
    -- and it repairs the case no amount of install-time care can: the member
    quits Claude an hour later and it takes our entry with it.
    """
    import sys
    from telescope_mcp.register_client import ensure_registered

    # Only the installed agent owns this registration. A source checkout must
    # never touch it: the test suite boots dashboards in temp directories, and
    # each one happily rewrote the member's real Claude config to point at a
    # venv interpreter and a scratch path that is deleted moments later. Claude
    # then reports "Server disconnected", which is exactly what happened.
    if not getattr(sys, "frozen", False):
        logger.debug("Not a packaged build — leaving Claude's config alone")
        return

    data_dir = str(pathlib.Path.cwd())
    while True:
        try:
            ensure_registered(sys.executable, data_dir)
        except Exception as exc:
            logger.debug("Registration check failed: %s", exc)
        time.sleep(300)


def _next_step() -> dict:
    """What this member should do right now, and what happens after that.

    Setting a telescope up is a sequence of handoffs, and each one used to
    assume the person would work out the next move themselves. They do not --
    the person who built this said he barely does. So one place decides, from
    the node's actual state, and the assistant leads with what it says instead
    of waiting to be asked.

    Ordered by what blocks what: no telescope is useless without an account,
    and an account is useless if the telescope was never found.
    """
    from telescope_mcp import session_store
    from telescope_mcp.register_client import installed_clients

    assistants = []
    try:
        assistants = installed_clients()
    except Exception:
        pass

    linked = False
    node_id = ""
    try:
        if _cloud is not None:
            node_id, key = _cloud.credentials()
            # A node registers itself anonymously, so credentials alone do
            # not mean anyone's account holds it: a saved session does.
            linked = bool(node_id and key and session_store.load())
    except Exception:
        pass

    with _state_lock:
        scope = bool(_state.get("telescope", {}).get("connected"))
        camera = bool(_state.get("camera", {}).get("connected"))

    step = {"assistants": assistants, "linked": linked,
            "telescope_connected": scope, "node_id": node_id}

    if not scope:
        step.update({
            "state": "no_telescope",
            "headline": "Let's find your telescope.",
            "say": "connect my telescope",
            "detail": ("First check it is on your home Wi-Fi, not making its "
                       "own network. Out of the box most smart telescopes make "
                       "their own network, and while they do this computer "
                       "cannot see them. The setup window shows how to switch "
                       "it over."),
        })
        return step

    if not linked:
        step.update({
            "state": "not_linked",
            "headline": "Your telescope is connected. Now join the network.",
            "say": "connect my telescope",
            "detail": ("No sign-up needed. It takes a moment, and then your "
                       "measurements start counting towards the network."),
        })
        return step

    if not camera:
        step.update({
            "state": "no_camera",
            "headline": "The telescope is linked, but its camera has not reported in.",
            "say": "is anything wrong?",
            "detail": "I can read the logs and tell you what is missing.",
        })
        return step

    step.update({
        "state": "ready",
        "headline": "Everything is connected. Your telescope observes on its own tonight.",
        "say": "what's the plan tonight?",
        "detail": ("You do not have to be awake for any of it. Ask in the "
                   "morning to see what it measured and imaged."),
    })
    return step


@app.route("/api/next-step")
def api_next_step():
    """The next thing this member should do, so nothing has to guess."""
    try:
        return jsonify(_next_step())
    except Exception as exc:
        logger.exception("Could not work out the next step")
        # Never leave the page with nothing to say.
        return jsonify({"state": "unknown",
                        "headline": "Let's see where your telescope is up to.",
                        "say": "is anything wrong?",
                        "detail": f"({type(exc).__name__})",
                        "assistants": []})


@app.route("/api/imaging/status", methods=["GET"])
def api_imaging_status():
    """Whether the imaging half of the night is running, and on what."""
    return jsonify(imaging_status())


@app.route("/api/stack/status", methods=["GET"])
def api_stack_status():
    with _stack_lock:
        return jsonify(dict(_stack_state))


@app.route("/api/stack/preview", methods=["GET"])
def api_stack_preview():
    with _stack_lock:
        png = _stack_preview_b64
    if not png:
        return jsonify({"error": "No stacked preview available yet"}), 404
    return Response(base64.b64decode(png), content_type="image/png")


@app.route("/api/pier-cam/snapshot")
def pier_cam_snapshot():
    with _pier_cam_frame_lock:
        frame = _pier_cam_frame
    if frame is None:
        return jsonify({"error": "No frame available"}), 404
    return Response(frame, content_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


# ── Object catalog ─────────────────────────────────────────────────────────────

_CATALOG_SKIP = frozenset([
    "Nonexistent object", "Duplicated record", "Object of other/unknown type",
])

def _build_dso_catalog() -> list[dict]:
    catalog: list[dict] = []
    for obj in _ongc_list():
        if obj.type in _CATALOG_SKIP or obj.coords is None:
            continue
        try:
            ra_h  = float(obj.coords[0][0] + obj.coords[0][1]/60 + obj.coords[0][2]/3600)
            d0    = obj.coords[1][0]
            sign  = -1 if d0 < 0 else 1
            dec_d = sign * float(abs(d0) + obj.coords[1][1]/60 + obj.coords[1][2]/3600)

            idents      = obj.identifiers
            messier_raw = idents[0]                      # "M042" or None
            names       = idents[3] or []

            if messier_raw:
                obj_id = "M" + str(int(messier_raw[1:]))
            elif obj.name.startswith("NGC"):
                obj_id = "NGC " + str(int(obj.name[3:]))
            elif obj.name.startswith("IC"):
                obj_id = "IC "  + str(int(obj.name[2:]))
            else:
                obj_id = obj.name

            catalog.append({
                "id":   obj_id,
                "name": names[0] if names else "",
                "type": obj.type,
                "ra":   round(ra_h,  4),
                "dec":  round(dec_d, 4),
            })
        except Exception:
            continue
    return catalog

_dso_catalog: list[dict] = _build_dso_catalog()
logger.info("DSO catalog built: %d objects", len(_dso_catalog))


@app.route("/api/catalog")
def api_catalog():
    return jsonify(_dso_catalog)


# ── Schedule execution ─────────────────────────────────────────────────────────

def _sched_cancelled() -> bool:
    with _sched_lock:
        return _sched_state["cancelled"]


# ── Never-idle: alternates, gap fill, starvation ───────────────────────────────

def _store_alternates(contingencies: dict) -> None:
    """Validate and stash the plan's contingency ladder. Replaced wholesale on
    each new plan; invalid alternates are dropped individually."""
    raw = contingencies.get("alternates") or []
    kept: list[dict] = []
    for alt in raw:
        if not isinstance(alt, dict):
            continue
        valid, err = _validate_schedule_items([alt])
        if err is not None:
            logger.debug("Alternate %s dropped by validator: %s",
                         alt.get("target", "?"), err)
            continue
        item = valid[0]
        item["expected_info"] = float(alt.get("expected_info", 0.0) or 0.0)
        kept.append(item)
    kept.sort(key=lambda a: -a["expected_info"])
    with _alternates_lock:
        _alternates.clear()
        _alternates.extend(kept)
        _alternates_used.clear()
    if kept:
        logger.info("Stored %d plan alternates for local fill", len(kept))


def _estimated_dwell_s(item: dict) -> float:
    """Estimated wall-clock cost of running an item now: exposures plus a
    slew/settle margin. time_series items cost their full window."""
    dur_min = float(item.get("duration_minutes", 0.0) or 0.0)
    if str(item.get("observation_mode", "")) == "time_series" and dur_min > 0:
        return dur_min * 60.0 + _GAP_FILL_MARGIN_S
    exp = float(item.get("expDur", 60) or 60)
    count = int(item.get("expCount", 1) or 1)
    return exp * count + _GAP_FILL_MARGIN_S


def _pick_gap_filler(alternates: list, gap_s: float, used: set) -> Optional[int]:
    """Index of the best unused alternate whose estimated dwell fits inside
    gap_s, or None. Pure — unit-testable without device state."""
    for i, alt in enumerate(alternates):
        if i in used:
            continue
        if _estimated_dwell_s(alt) <= gap_s:
            return i
    return None


def _next_alternate(gap_s: Optional[float] = None) -> Optional[dict]:
    """Pop the best unused alternate (optionally constrained to fit a gap),
    marking it used. Returns a copy safe to mutate."""
    with _alternates_lock:
        if gap_s is None:
            idx = next((i for i in range(len(_alternates))
                        if i not in _alternates_used), None)
        else:
            idx = _pick_gap_filler(_alternates, gap_s, _alternates_used)
        if idx is None:
            return None
        _alternates_used.add(idx)
        return dict(_alternates[idx])


def _is_dark_now() -> bool:
    """True when the sun is below the observing threshold (best-effort)."""
    if _safety_mgr is None:
        return False
    try:
        s = _safety_mgr.status()
    except Exception:
        return False
    sun = s.get("sun_elevation")
    thr = s.get("dawn_threshold", -18.0)
    if not isinstance(sun, (int, float)) or not isinstance(thr, (int, float)):
        return False
    return sun <= thr


def _mark_work_starved() -> None:
    """Plan + alternates exhausted with dark time left: raise the flag the
    heartbeat carries so cloud reflow tops this node up within ~1 tick."""
    if _work_starved.is_set():
        return
    _work_starved.set()
    logger.info("Work-starved: plan and alternates exhausted with dark "
                "time remaining — signalling cloud for top-up")
    _telemetry.event("work_starved", severity="info", detail={})
    if _cloud is not None:
        try:
            _cloud.request_heartbeat()
        except Exception:
            pass


def _start_wait_seconds(start_str: str, now: Optional[time.struct_time] = None) -> float:
    """Seconds to wait before an item's HH:MM local start time.

    Times carry no date, so the delay is interpreted modulo 24 h: anything up
    to 8 h in the past is an overdue item that should run immediately (0);
    everything else is tonight's future and is waited for in full.  (An
    earlier 2 h wait cap made a plan received at dusk execute the whole night
    back-to-back, missing every transit window.)  Returns 0 on parse errors.
    """
    try:
        sh, sm = map(int, start_str.split(":"))
    except (ValueError, AttributeError):
        return 0.0
    if not (0 <= sh < 24 and 0 <= sm < 60):
        return 0.0
    now = now or time.localtime()
    target_s = sh * 3600 + sm * 60
    now_s    = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    wait_s   = float(target_s - now_s)
    if wait_s < 0:
        wait_s += 86400.0
    if wait_s >= 16 * 3600:
        return 0.0  # started < 8 h ago — overdue, run now
    return wait_s


def _sched_prepare_mount() -> None:
    """Best-effort site/time sync + unpark + tracking-on before a run, gated on safety."""
    if _tel is None:
        return
    # Issue #149: give the mount the right clock/site before anything moves.
    _sync_mount_site_time("schedule_prep")
    if _safety_mgr is not None and not _safety_mgr.is_safe():
        logger.warning("Schedule: system unsafe at startup — not unparking")
        return
    try:
        with _device_lock:
            if _tel.is_parked():
                logger.info("Schedule: unparking mount")
                _tel.unpark()
            if not _tel.is_tracking():
                logger.info("Schedule: enabling tracking")
                _tel.set_tracking(True)
                _sync_mount_site_time("tracking_on")
    except Exception as exc:
        if _is_below_horizon_device_error(exc):
            logger.warning("Schedule: mount preparation hit below-horizon "
                           "tracking refusal (%s) — continuing; items will "
                           "be skipped individually if still down", exc)
        else:
            logger.warning("Schedule: mount preparation failed: %s", exc)


# Consecutive failed frames before an item is given up.
_MAX_FAILED_FRAMES_IN_A_ROW = 3


def _run_frame_slots(exp_count: int, frame_or_retry) -> None:
    """Take *exp_count* frames, retrying a failed frame within the budget.

    The frame number advances only when a frame is really acquired, so a
    failure spends the failure budget instead of an exposure slot. Counting
    the failed attempt as a slot ended a one-frame observation after a single
    failed frame, before the three-failure limit was ever reached.
    """
    frame = 0
    while frame < exp_count:
        outcome = frame_or_retry(frame + 1, exp_count)
        if outcome == "stop":
            return
        if outcome == "ok":
            frame += 1


def _run_schedule_observation(idx: int, item: dict) -> None:
    """Run a single scheduled observation. Exceptions here skip only this item."""
    target    = str(item.get("target", "Unknown"))
    ra        = float(item.get("ra", 0))      # decimal hours
    dec       = float(item.get("dec", 0))
    exp_dur   = float(item.get("expDur", 60))
    exp_count = int(item.get("expCount", 1))
    binning   = max(1, int(item.get("binning", 1)))
    start_str = item.get("startTime", "")
    starts_at_utc = str(item.get("starts_at_utc") or "")
    latest_start_utc = str(item.get("latest_start_utc") or "")
    obs_mode  = item.get("observation_mode", "single_epoch")
    duration_minutes = float(item.get("duration_minutes", 0.0))

    with _sched_lock:
        _sched_state.update({
            "current_idx": idx,
            "current_target": target,
            "current_phase": "waiting",
            "current_frame": 0,
            "total_frames": exp_count,
            "frames_completed": 0,
            "current_item_id": str(item.get("item_id") or ""),
            "current_filter": str(item.get("filter") or ""),
            "cancel_after_frame": False,
            "current_item_outcome": "started",
            "current_failure_reason": "",
            # Commanded equatorial target (hours / degrees) for issue #116
            # pointing checks — independent of live ALPACA RA/Dec.
            "current_ra": ra,
            "current_dec": dec,
        })

    # Upgraded agents use absolute UTC. Legacy HH:MM remains a fallback.
    wait_s = 0.0
    if starts_at_utc:
        try:
            start_dt = datetime.fromisoformat(starts_at_utc.replace("Z", "+00:00"))
            wait_s = max(0.0, (start_dt - datetime.now(timezone.utc)).total_seconds())
        except ValueError:
            logger.warning("Schedule: invalid starts_at_utc for %s", target)
    elif start_str:
        wait_s = _start_wait_seconds(start_str)
    if wait_s > 0:
        logger.info("Schedule: waiting %.0f s for %s", wait_s, target)
        deadline = time.monotonic() + wait_s
        while (time.monotonic() < deadline and not _sched_cancelled()
               and _tonight_allows_observing()):
            time.sleep(1)

    # Issue #258: a pending decision no longer cancels a running schedule, so
    # an item that was waiting for its start time must look at tonight's
    # intent again before it slews (review on #309).
    if not _sched_cancelled() and not _tonight_allows_observing():
        reason = (_tonight_intent().get("reason")
                  or _tonight_intent().get("status")
                  or "tonight intent says stop")
        logger.info("Schedule: not slewing to %s — tonight's intent says stop (%s)",
                    target, reason)
        with _sched_lock:
            _sched_state["current_item_outcome"] = "skipped"
            _sched_state["current_failure_reason"] = (
                f"tonight intent: {reason}")[:300]
        return

    if latest_start_utc:
        try:
            latest = datetime.fromisoformat(latest_start_utc.replace("Z", "+00:00"))
            if datetime.now(timezone.utc) > latest:
                raise RuntimeError("latest start window elapsed")
        except ValueError:
            raise RuntimeError("invalid latest_start_utc")

    if _sched_cancelled():
        return

    # ── Slew ────────────────────────────────────────────────────────────────
    with _sched_lock:
        _sched_state["current_phase"] = "slewing"

    slew_ok = False
    if _tel is not None:
        rejection = _slew_rejection(ra, dec)
        if rejection is not None:
            logger.warning("Schedule: skipping %s — slew rejected: %s", target, rejection)
            with _sched_lock:
                _sched_state["error"] = f"{target}: {rejection}"
                _sched_state["current_item_outcome"] = "skipped"
                _sched_state["current_failure_reason"] = rejection
            _telemetry.event("slew_rejected", severity="warning", target=target,
                             detail={"reason": rejection})
            return
        # Refuse schedule goto while MCP node_expose owns the camera
        # (Starfront 2026-09-20/21 mid-expose re-slew / Dec +61° path).
        if _manual_expose_owns_camera():
            logger.error(
                "Schedule: refusing slew to %s — manual node_expose owns "
                "camera (mid-expose hijack)",
                target,
            )
            with _sched_lock:
                _sched_state["error"] = (
                    f"{target}: refused slew — manual expose active"
                )
                _sched_state["current_item_outcome"] = "skipped"
                _sched_state["current_failure_reason"] = (
                    "manual expose active (mid-expose hijack refuse)"
                )
            _telemetry.event(
                "slew_refused_manual_expose", severity="warning", target=target,
            )
            return
        logger.info("Schedule: slewing to %s RA=%.4f h Dec=%.4f°", target, ra, dec)
        try:
            with _device_lock:
                # Issue #258 review: the wait for the device lock can be long.
                # Look at the cancel flag and tonight's intent again once the
                # lock is held, right before the command goes out.
                if _sched_cancelled():
                    return
                if not _tonight_allows_observing():
                    reason = (_tonight_intent().get("reason")
                              or _tonight_intent().get("status")
                              or "tonight intent says stop")
                    logger.info("Schedule: not slewing to %s — tonight's "
                                "intent changed while waiting for the mount "
                                "(%s)", target, reason)
                    with _sched_lock:
                        _sched_state["current_item_outcome"] = "skipped"
                        _sched_state["current_failure_reason"] = (
                            f"tonight intent: {reason}")[:300]
                    return
                _tel.begin_slew(ra, dec)
                _remember_commanded_slew(ra, dec, label=f"schedule:{target}")
            slew_ok = _wait_slew_complete(timeout=180.0)
            if slew_ok and not _verify_pointing(ra, dec, label=f"post-slew {target}"):
                logger.warning(
                    "Schedule: post-slew pointing off target for %s — "
                    "commanding one reslew (issue #116)", target,
                )
                try:
                    with _device_lock:
                        _tel.begin_slew(ra, dec)
                    slew_ok = _wait_slew_complete(timeout=180.0)
                    if slew_ok:
                        slew_ok = _verify_pointing(
                            ra, dec, label=f"post-reslew {target}")
                except Exception as exc:
                    logger.error("Schedule: reslew after off-target failed for %s: %s",
                                 target, exc)
                    slew_ok = False
            if slew_ok:
                logger.info("Schedule: slew complete → %s", target)
            else:
                logger.error("Schedule: slew to %s timed out — skipping exposures", target)
                with _sched_lock:
                    _sched_state["error"] = f"Slew to {target} timed out"
                    _sched_state["current_item_outcome"] = "failed"
                    _sched_state["current_failure_reason"] = "slew timeout"
                _telemetry.event("slew_failed", severity="error", target=target,
                                 detail={"reason": "timeout", "timeout_s": 180})
        except Exception as exc:
            if _is_below_horizon_device_error(exc):
                reason = f"below horizon (device): {exc}"
                logger.warning("Schedule: skipping %s — %s", target, reason)
                with _sched_lock:
                    _sched_state["error"] = f"{target}: {reason}"
                    _sched_state["current_item_outcome"] = "skipped"
                    _sched_state["current_failure_reason"] = reason[:500]
                _telemetry.event("slew_rejected", severity="warning", target=target,
                                 detail={"reason": reason[:300], "device_error": True})
                return
            logger.error("Schedule: slew failed for %s: %s", target, exc)
            with _sched_lock:
                _sched_state["error"] = f"Slew to {target} failed: {exc}"
                _sched_state["current_item_outcome"] = "failed"
                _sched_state["current_failure_reason"] = str(exc)[:500]
            _telemetry.event("slew_failed", severity="error", target=target,
                             detail={"reason": str(exc)[:300]})
    else:
        logger.warning("Schedule: telescope not connected — skipping slew for %s", target)
        _telemetry.event("device_disconnect", severity="error", target=target,
                         detail={"reason": "telescope not connected during schedule"})
        with _sched_lock:
            _sched_state["current_item_outcome"] = "failed"
            _sched_state["current_failure_reason"] = "telescope disconnected"

    if _sched_cancelled():
        return

    # Don't expose if the slew didn't confirm a settled, on-target mount.
    if _tel is not None and not slew_ok:
        return

    # ── Expose ────────────────────────────────────────────────────────────────
    def _take_frame(frame: int, total: int) -> bool:
        """Take one exposure. Returns False if cancelled, True otherwise."""
        if _sched_cancelled():
            return False
        with _sched_lock:
            _sched_state["current_phase"] = "exposing"
            _sched_state["current_frame"] = frame
            _sched_state["total_frames"]  = total

        logger.info("Schedule: %s frame %d/%d (%.1fs bin%d)",
                    target, frame, total, exp_dur, binning)

        if _cam is None:
            logger.warning("Schedule: camera not connected — skipping exposure for %s", target)
            with _sched_lock:
                _sched_state["current_item_outcome"] = "failed"
                _sched_state["current_failure_reason"] = "camera disconnected"
            return False

        fits_save_path: Optional[str] = None
        with _state_lock:
            phot_enabled = _state["photometry"]["enabled"]
        if phot_enabled:
            # Prefer NodeAgent fits_export/ over ad-hoc Desktop saves (issue #120).
            safe_tgt = "".join(
                c if c.isalnum() or c in "-_ " else "_" for c in target
            ).strip()
            export_dir = _fits_export_dir()
            date_dir = pathlib.Path(export_dir) / time.strftime(
                "%Y-%m-%d", time.gmtime()
            )
            fits_save_path = str(
                date_dir / f"{safe_tgt}_{frame:02d}_{int(time.time())}.fits"
            )

        def _cancel_if_off_target() -> bool:
            # Abort mid-expose if the schedule was cancelled, a human abort
            # arrived, OR the mount started slewing / left the commanded
            # field (Seestar app / firmware uncommanded slew — issues #116/#120).
            if _sched_cancelled() or _expose_cancel.is_set():
                return True
            if _mount_left_target(ra, dec):
                logger.error(
                    "Schedule: mount left %s mid-expose — aborting frame "
                    "(issues #116/#120)", target,
                )
                return True
            return False

        def _reslew_to_target(reason: str) -> bool:
            if _tel is None:
                return False
            # Manual node_expose owns the camera — do not steal the mount.
            if _manual_expose_owns_camera():
                logger.error(
                    "Schedule: refusing reslew to %s after %s — manual "
                    "expose active (mid-expose hijack)",
                    target, reason,
                )
                return False
            logger.warning(
                "Schedule: reslewing to %s after %s (issues #116/#120/#123)",
                target, reason,
            )
            try:
                _clear_latch_before_recovery_slew(label=f"schedule-{reason}")
                with _device_lock:
                    _tel.begin_slew(ra, dec)
                    _remember_commanded_slew(ra, dec, label=f"schedule:{target}")
                if not _wait_slew_complete(timeout=180.0):
                    return False
                return _verify_pointing(ra, dec, label=f"reslew-{reason} {target}")
            except Exception as reslew_exc:
                logger.error("Schedule: reslew to %s failed: %s", target, reslew_exc)
                return False

        def _do_one_expose() -> Optional[str]:
            """Expose, gate pointing at ImageReady, then download.

            Raises ExposureCancelled when cancel_check trips mid-expose OR
            when ALPACA is off-target / slewing immediately after readout
            (ImageReady). Caller verifies / reslews *outside* the device
            lock so a reslew cannot deadlock on ``_device_lock``.

            A later post-download park slew is *not* raised here — once we
            confirm on-target at ImageReady the FITS is kept for photometry
            (issue #120).

            Camera-drop mid-expose (issue #123): reconnect once, then raise
            ExposureCancelled so the existing abort+reslew+retry path runs.
            """
            # Checked the moment ImageReady fires, not after expose() returns:
            # the mount can jump as soon as the frame is read out (#120, #128).
            at_ready: dict = {}

            def _gate_at_image_ready() -> None:
                at_ready["on_target"] = _verify_pointing(
                    ra, dec, label=f"at-ImageReady {target} f{frame}")

            try:
                with _device_lock:
                    _cam.set_binning(binning)
                    _cam.expose(
                        duration=exp_dur, light=True,
                        cancel_check=_cancel_if_off_target,
                        on_image_ready=_gate_at_image_ready,
                        stop_check=lambda: (_sched_cancelled()
                                            or _expose_cancel.is_set()),
                    )
                    # Before the slow imagearray pull.
                    if "on_target" not in at_ready:
                        _gate_at_image_ready()
                    if not at_ready["on_target"]:
                        raise ExposureCancelled(
                            "pointing off-target at ImageReady (issue #120)"
                        )
                    return _capture_image(
                        fits_path=fits_save_path, exp_dur=exp_dur, target=target,
                    )
            except ExposureCancelled:
                raise
            except Exception as cam_drop_exc:
                if not _camera_unreachable_exc(cam_drop_exc):
                    raise
                logger.error(
                    "Schedule: camera dropped during expose of %s (%s) — "
                    "reconnecting (issue #123)", target, cam_drop_exc,
                )
                if not _reconnect_camera_after_drop(reason=str(cam_drop_exc)[:200]):
                    raise
                # Treat as mid-expose abort so caller reslews + retries once.
                raise ExposureCancelled(
                    f"camera dropped mid-expose; reconnected ({cam_drop_exc})"
                ) from cam_drop_exc

        def _discard_fits() -> None:
            if fits_save_path and pathlib.Path(fits_save_path).exists():
                try:
                    pathlib.Path(fits_save_path).unlink()
                except Exception:
                    pass

        def _enqueue_on_target_frame(b64: Optional[str]) -> None:
            # on_target_at_image_ready=True by construction of _do_one_expose.
            # A post-readout park slew must not poison this FITS (issue #120).
            if (_mount_left_target(ra, dec)
                    and not _post_readout_slew_poisons_fits(True)):
                logger.info(
                    "Schedule: mount left %s after ImageReady (post-readout "
                    "slew) — keeping on-target fits_export frame for "
                    "photometry (issue #120)",
                    target,
                )
            if b64:
                _store_history_image(target, exp_dur, binning, frame, total, b64)
            if fits_save_path and pathlib.Path(fits_save_path).exists():
                # Pass commanded coords so photometry/recenter aim at the named
                # target even if FITS RA/DEC later recorded a parked mount.
                _enqueue_photometry(
                    fits_save_path,
                    target_name=target,
                    ra_deg=float(ra) * 15.0,
                    dec_deg=float(dec),
                )

        try:
            _pier_cam_pause.set()
            _expose_cancel.clear()
            time.sleep(0.1)
            # Pre-expose pointing check: do not open the shutter on a wrong field.
            if not _verify_pointing(ra, dec, label=f"pre-expose {target} f{frame}"):
                if not _reslew_to_target("pre-expose-off-target"):
                    with _sched_lock:
                        _sched_state["current_item_outcome"] = "failed"
                        _sched_state["current_failure_reason"] = (
                            "pointing off-target before expose (issues #116/#120)"
                        )
                    return False

            b64 = _do_one_expose()
            # Reaching here means on-target at ImageReady — do not discard if
            # firmware parks during/after download (issue #120).
            _enqueue_on_target_frame(b64)
        except ExposureCancelled:
            logger.warning("Schedule: frame %d of %s aborted", frame, target)
            if _sched_cancelled():
                return False
            # Mid-expose or at-ImageReady uncommanded slew: one reslew + retry
            # so the night does not silently skip the target (issues #116/#120).
            _discard_fits()
            if _reslew_to_target("mid-expose-abort"):
                try:
                    b64 = _do_one_expose()
                    _enqueue_on_target_frame(b64)
                except Exception as retry_exc:
                    logger.error(
                        "Schedule: mid-expose retry failed for %s: %s",
                        target, retry_exc,
                    )
                    with _sched_lock:
                        _sched_state["current_item_outcome"] = "failed"
                        _sched_state["current_failure_reason"] = str(retry_exc)[:500]
                    return False
            else:
                with _sched_lock:
                    _sched_state["current_item_outcome"] = "failed"
                    _sched_state["current_failure_reason"] = (
                        "mount left target mid-expose (issues #116/#120)"
                    )
                return False
        except Exception as exc:
            logger.error("Schedule: exposure failed %s frame %d: %s", target, frame, exc)
            _telemetry.event("exposure_failed", severity="error", target=target,
                             detail={"frame": frame, "reason": str(exc)[:300]})
            with _sched_lock:
                # Honor deferred cancel_after_frame before early-returning so a
                # time-critical interrupt / task cancel is not lost when the
                # next item resets cancel_after_frame (Codex #77 P1).
                if _sched_state.get("cancel_after_frame"):
                    _sched_state["cancelled"] = True
                _sched_state["current_item_outcome"] = "failed"
                _sched_state["current_failure_reason"] = str(exc)[:500]
            # Do not count this attempted frame as completed (Codex #77 P2).
            return False
        finally:
            # Issue #133/#127: clear firmware capture-active after each schedule
            # frame so the next StartExposure does not 1279.
            try:
                if _cam is not None and hasattr(_cam, "clear_capture_latch"):
                    _cam.clear_capture_latch(settle_s=8.0)
            except Exception as latch_exc:
                logger.warning(
                    "Schedule post-expose clear_capture_latch failed: %s", latch_exc,
                )
            _pier_cam_pause.clear()
        with _sched_lock:
            _sched_state["frames_completed"] = (
                int(_sched_state.get("frames_completed") or 0) + 1
            )
            if _sched_state.get("cancel_after_frame"):
                _sched_state["cancelled"] = True
                _sched_state["current_item_outcome"] = "cancelled"
                return False
        return True

    failures_in_a_row = 0

    def _frame_or_retry(frame: int, total: int) -> str:
        """Take one frame: "ok" acquired, "retry" again, "stop" end item."""
        nonlocal failures_in_a_row
        if _take_frame(frame, total):
            failures_in_a_row = 0
            with _sched_lock:
                if _sched_state.get("current_item_outcome") == "failed":
                    _sched_state["current_item_outcome"] = "started"
                    _sched_state["current_failure_reason"] = ""
            return "ok"
        failures_in_a_row += 1
        if (_sched_cancelled()
                or failures_in_a_row >= _MAX_FAILED_FRAMES_IN_A_ROW):
            return "stop"
        _wait_for_link()
        return "stop" if _sched_cancelled() else "retry"

    if obs_mode == "time_series" and duration_minutes > 0:
        # Continuous monitoring for the full transit/time-series window.
        deadline = time.monotonic() + duration_minutes * 60.0
        estimated_total = max(exp_count, int(duration_minutes * 60.0 / max(exp_dur, 1)))
        frame = 0
        logger.info("Schedule: time-series on %s for %.0f min (~%d frames)",
                    target, duration_minutes, estimated_total)
        with _sched_lock:
            _sched_state["current_phase"] = "exposing"
            _sched_state["total_frames"]  = estimated_total
        while time.monotonic() < deadline and not _sched_cancelled():
            frame += 1
            remaining_s = deadline - time.monotonic()
            if remaining_s < exp_dur * 0.5:
                break  # not enough time for a useful frame
            if _frame_or_retry(frame, estimated_total) == "stop":
                return
    else:
        # A failed frame is retried in place; it does not spend a slot.
        _run_frame_slots(exp_count, _frame_or_retry)


def _wait_for_darkness(max_wait_s: float = 16 * 3600) -> bool:
    """Block until the sun is below the dawn threshold (i.e. observing dark).

    Cloud plans can arrive at any time of day (the cloud replans every couple
    of hours); starting them immediately used to burn every item against the
    daytime safety latch in seconds, consuming the plan before nightfall.

    Returns True when it's dark (or darkness can't be determined), False when
    cancelled or the wait timed out.
    """
    if _safety_mgr is None:
        return True
    deadline = time.monotonic() + max_wait_s
    announced = False
    while time.monotonic() < deadline:
        if _sched_cancelled():
            return False
        try:
            status = _safety_mgr.status()
        except Exception:
            return True
        if status.get("dry_run"):
            return True  # admin dry-run testing mode — ignore actual sun position
        sun = status.get("sun_elevation")
        threshold = status.get("dawn_threshold", -18.0)
        if sun is None:
            return True  # no location configured — can't gate on darkness
        twilight_latched = (not status.get("safe", True)
                            and is_twilight_stop_reason(status.get("reason", "")))
        if sun <= threshold and not twilight_latched:
            return True
        if not announced:
            announced = True
            logger.info("Schedule: sun at %.1f° (threshold %.1f°) — waiting for dark",
                        sun, threshold)
            with _sched_lock:
                _sched_state["current_phase"] = "waiting_for_dark"
        # Sleep ~30 s between sun checks, but stay responsive to cancellation
        # (a superseding cloud plan cancels a waiting schedule and expects it
        # to unwind within seconds).
        for _ in range(30):
            if _sched_cancelled():
                return False
            time.sleep(1)
    logger.warning("Schedule: darkness wait timed out after %.0f h", max_wait_s / 3600)
    return False



def _aavso_research_block_reason(source: str = "manual") -> Optional[str]:
    """Refuse AAVSO-aimed schedules when dry_run or credentials/code are unset.

    Interrupts (GRB / time-critical) are not gated — losing one of those is
    worse than a dry-run submission. Cloud plans and manual runs are research
    photometry aimed at AAVSO, so they must be ready first (issue #65).
    """
    if source == "interrupt":
        return None
    try:
        pf = _aavso_preflight(_load_config(), cloud_connected=_cloud is not None)
    except Exception as exc:
        logger.error("AAVSO preflight raised — refusing schedule: %s", exc)
        return ("AAVSO research blocked — could not read aavso config. "
                "Check config.yaml (aavso.observer_code, aavso.username/password, "
                "aavso.dry_run).")
    if pf.get("ok"):
        return None
    return str(pf.get("message") or "AAVSO research blocked — fix aavso config.")


def _run_schedule_bg(items: list, source: str = "manual",
                     wait_for_dark: bool = False) -> Optional[str]:
    """Background thread: slew + expose for each scheduled observation.

    Returns "aborted" when an abort refused the run, "held" when another
    schedule or directed work had the scope (an interrupt batch should wait
    and try again), and None otherwise.
    """
    blocked = _aavso_research_block_reason(source)
    if blocked:
        logger.error("Schedule refused (%s): %s", source, blocked)
        with _sched_lock:
            _sched_state.update({
                "running": False, "cancelled": False,
                "current_idx": -1, "current_target": "",
                "current_phase": "blocked_aavso",
                "current_frame": 0, "total_frames": 0,
                "frames_completed": 0,
                "completed": 0, "total": len(items), "error": blocked,
                "source": source,
                "started_at": None,
                "items": [],
            })
        _telemetry.event("schedule_blocked_aavso", severity="error",
                         detail={"source": source, "reason": blocked[:300],
                                 "items": len(items)})
        return

    with _sched_lock:
        # Issue #259: decide admission in the same critical section that
        # marks the runner started, so an abort cannot slip in between.
        refused = None
        if source in ("cloud", "interrupt") and _sched_abort_latched():
            refused = "the schedule was aborted; run it again to resume"
        elif source == "interrupt" and any(
                it.get("_abort_gen", _sched_abort_generation())
                != _sched_abort_generation() for it in items):
            # Accepted before an abort that has since been cleared. The abort
            # bumps the generation before it takes _sched_lock, so this check
            # and the abort cannot interleave.
            refused = "the schedule was aborted after these were queued"
        elif source == "interrupt" and _sched_state["running"]:
            refused = "another schedule is running"
        if refused:
            if not _sched_state["running"]:
                _sched_state.update({"current_phase": "held_aborted"
                                     if "aborted" in refused else "held",
                                     "error": refused, "source": source})
        else:
            _sched_state.update({
                "running": True, "cancelled": False,
                "current_idx": -1, "current_target": "",
                "current_phase": "starting",
                "current_frame": 0, "total_frames": 0,
                "frames_completed": 0,
                "completed": 0, "total": len(items), "error": None,
                "source": source,
                "started_at": time.time(),
                "items": [
                    {
                        "target":    it.get("target", "Unknown"),
                        "ra":        it.get("ra"),
                        "dec":       it.get("dec"),
                        "expDur":    it.get("expDur"),
                        "expCount":  it.get("expCount"),
                        "startTime": it.get("startTime", ""),
                        "filter":    it.get("filter", ""),
                        "item_id":   it.get("item_id", ""),
                    }
                    for it in items
                ],
            })
    if refused:
        logger.warning("Schedule refused (%s): %s", source, refused)
        _telemetry.event("schedule_refused", severity="info",
                         detail={"source": source, "reason": refused,
                                 "items": len(items)})
        return "aborted" if "aborted" in refused else "held"
    imaging_handoff = False
    logger.info("Schedule started: %d observations", len(items))
    _telemetry.event("schedule_started", severity="info",
                     detail={"items": len(items), "source": source,
                             "wait_for_dark": wait_for_dark})

    if wait_for_dark and not _wait_for_darkness():
        with _sched_lock:
            cancelled = _sched_state["cancelled"]
            _sched_state["running"] = False
            _sched_state["current_phase"] = "cancelled" if cancelled else "done"
        _telemetry.event("schedule_abandoned_before_dark",
                         severity="info" if cancelled else "warning",
                         detail={"cancelled": cancelled, "source": source})
        return

    # Refuse mount motion while stood down — prepare_mount unparks/tracks and
    # used to run before the per-item tonight check.
    if not _tonight_allows_observing():
        reason = (_tonight_intent().get("reason")
                  or _tonight_intent().get("status")
                  or "tonight intent says stop")
        logger.info("Schedule: not preparing mount — tonight intent says stop (%s)",
                    reason)
        with _sched_lock:
            _sched_state["running"] = False
            _sched_state["current_phase"] = "stood_down"
            _sched_state["error"] = f"stood down: {reason}"[:300]
        _telemetry.event("schedule_blocked_stood_down", severity="info",
                         detail={"source": source, "reason": str(reason)[:200]})
        return

    # Autonomous runs that start right after a service restart can beat the
    # supervisor's device reconnect — give it a couple of minutes rather than
    # burning every item against a not-yet-connected telescope.
    if source in ("cloud", "interrupt") and _tel is None and items:
        logger.info("Schedule: telescope not connected yet — waiting up to 180 s")
        deadline = time.monotonic() + 180
        while (_tel is None and time.monotonic() < deadline
               and not _sched_cancelled() and _tonight_allows_observing()):
            time.sleep(2)
        if _tel is None and not _sched_cancelled() and _tonight_allows_observing():
            _telemetry.event(
                "device_disconnect", severity="error",
                detail={"reason": "telescope never connected before schedule start",
                        "waited_s": 180})

    # Recheck after the reconnect wait: stand-down can land mid-wait and park,
    # and prepare_mount would otherwise unpark again (Codex P1).
    if _sched_cancelled() or not _tonight_allows_observing():
        reason = (_tonight_intent().get("reason")
                  or _tonight_intent().get("status")
                  or "cancelled or stood down")
        logger.info("Schedule: skipping mount prep after wait (%s)", reason)
        with _sched_lock:
            cancelled = _sched_state["cancelled"] or not _tonight_allows_observing()
            _sched_state["running"] = False
            _sched_state["current_phase"] = (
                "stood_down" if not _tonight_allows_observing()
                else ("cancelled" if cancelled else "done"))
            if not _tonight_allows_observing():
                _sched_state["error"] = f"stood down: {reason}"[:300]
        _telemetry.event("schedule_blocked_stood_down", severity="info",
                         detail={"source": source, "reason": str(reason)[:200],
                                 "after_reconnect_wait": True})
        return

    # Issue #259: the darkness and reconnect waits can be long. An abort or
    # directed work (a stack, centering, a control-lock holder) that began
    # meanwhile wins; an unattended runner must not unpark and slew now.
    if source in ("cloud", "interrupt"):
        held = None
        if _sched_abort_latched():
            held = "the schedule was aborted; run it again to resume"
        elif source == "interrupt" and any(
                it.get("_abort_gen", _sched_abort_generation())
                != _sched_abort_generation() for it in items):
            held = "the schedule was aborted after these were queued"
        elif source == "interrupt":
            holder = _directed_work_holder()
            if holder:
                held = f"{holder} is driving the scope"
        if held:
            logger.info("Schedule: not preparing mount after wait (%s)", held)
            with _sched_lock:
                _sched_state["running"] = False
                _sched_state["current_phase"] = (
                    "held_aborted" if "aborted" in held else "held")
                _sched_state["error"] = held[:300]
            _telemetry.event("schedule_refused", severity="info",
                             detail={"source": source, "reason": held[:200],
                                     "after_wait": True})
            return "aborted" if "aborted" in held else "held"

    _sched_prepare_mount()

    gap_fill_min_s = 900.0
    try:
        gap_fill_min_s = float(_load_config().get("cloud", {})
                               .get("gap_fill_min_s", 900))
    except Exception:
        pass

    try:
        queued_item_ids = {str(i.get("item_id") or "") for i in items}
        for idx, item in enumerate(items):
            if _sched_cancelled():
                break
            # Tonight's intent is re-checked per item, not just at the start:
            # a member can stand the telescope down mid-night, and the weather
            # can close in after the run began.
            if not _tonight_allows_observing():
                logger.info("Schedule: stopping — tonight's intent says stop (%s)",
                            _tonight_intent().get("reason", ""))
                break
            # A bounded research block hands the rest of the night to imaging.
            if _research_window_expired():
                logger.info("Schedule: research block complete after %.1f h — "
                            "remaining items released for imaging",
                            float((_tonight_intent().get("proposal") or {})
                                  .get("research_hours") or 0.0))
                _telemetry.event("research_window_complete", severity="info",
                                 detail={"completed": idx, "total": len(items)})
                # Hand over rather than simply stopping. Without this the night
                # ended here: the log claimed the rest was "released for
                # imaging" and nothing was listening, so a member who asked for
                # two hours of research and then a picture got the research and
                # a parked telescope.
                imaging_handoff = True
                break
            # ── Gap fill: a dead wait before this item's start time is spent
            # on an alternate that fits, instead of sleeping (cloud plans only;
            # never shave the margin before a time-series window).
            if source == "cloud":
                while not _sched_cancelled():
                    wait_s = _start_wait_seconds(item.get("startTime", ""))
                    if wait_s < gap_fill_min_s:
                        break
                    filler = _next_alternate(gap_s=wait_s - _GAP_FILL_MARGIN_S)
                    if filler is None:
                        break
                    filler["startTime"] = ""   # run now — we ARE the gap
                    logger.info("Schedule: filling %.0f s gap before %s with "
                                "alternate %s", wait_s,
                                item.get("target", "?"),
                                filler.get("target", "?"))
                    try:
                        _run_schedule_observation(idx, filler)
                    except Exception as exc:
                        logger.error("Schedule: gap-fill %s failed: %s",
                                     filler.get("target", "?"), exc)
            _wait_for_link()
            if _sched_cancelled() or not _tonight_allows_observing():
                break
            try:
                _run_schedule_observation(idx, item)
            except Exception as exc:
                # A single bad observation must not abort the whole night.
                logger.error("Schedule: observation %d (%s) failed: %s",
                             idx, item.get("target", "?"), exc)
                with _sched_lock:
                    _sched_state["error"] = str(exc)
            with _sched_lock:
                _sched_state["completed"] = idx + 1
            logger.info("Schedule: ✓ %s (%d/%d)",
                        item.get("target", "?"), idx + 1, len(items))

        # ── End-of-plan fill: the plan is exhausted but the night isn't.
        # Run remaining alternates (ignoring their start times) until dawn,
        # cancellation, or exhaustion; then signal work starvation so cloud
        # reflow tops us up.
        if source == "cloud" and not _sched_cancelled():
            fill_idx = len(items)
            while not _sched_cancelled() and _is_dark_now():
                alt = _next_alternate()
                if alt is None:
                    _mark_work_starved()
                    break
                alt["startTime"] = ""   # run now — leftover dark time
                logger.info("Schedule: plan exhausted, dark time left — "
                            "running alternate %s", alt.get("target", "?"))
                try:
                    _run_schedule_observation(fill_idx, alt)
                except Exception as exc:
                    logger.error("Schedule: end-of-plan alternate %s failed: %s",
                                 alt.get("target", "?"), exc)
                fill_idx += 1
    except Exception as exc:
        logger.error("Schedule crashed: %s", exc)
        with _sched_lock:
            _sched_state["error"] = str(exc)
        _telemetry.event("schedule_crashed", severity="error",
                         detail={"error": str(exc)[:300]})
    finally:
        with _sched_lock:
            _sched_state["running"] = False
            _sched_state["current_phase"] = (
                "cancelled" if _sched_state["cancelled"] else "done"
            )
            # A finished or aborted run has no current target. Leaving its
            # last item here steered later recenters to that field (#264,
            # #275); the name stays readable as last_target.
            if _sched_state.get("current_target"):
                _sched_state["last_target"] = _sched_state["current_target"]
            _sched_state.update({"current_target": "", "current_ra": None,
                                 "current_dec": None, "current_item_id": ""})
            completed = _sched_state["completed"]
            error = _sched_state["error"]
            cancelled = _sched_state["cancelled"]
        logger.info("Schedule finished")
        _telemetry.event(
            "schedule_finished", severity="info",
            detail={"completed": completed, "total": len(items),
                    "cancelled": cancelled, "error": error, "source": source})

    # The imaging half of the night. Outside the finally block so the schedule
    # is properly marked done first -- imaging is a separate activity, not a
    # continuation of the run, and reporting the research as still in progress
    # while stacking would misdescribe what the telescope is doing.
    if imaging_handoff and not cancelled and _tonight_allows_observing():
        try:
            _run_imaging_block()
        except Exception as exc:
            logger.warning("Imaging block failed: %s", exc)
            _telemetry.event("imaging_failed", severity="warning",
                             detail={"error": str(exc)[:200]})


def _resync_schedule_from_cloud() -> tuple[dict, int]:
    """Non-admin refill: re-deliver the accepted cloud plan into the local runner.

    Returns (payload, http_status).
    """
    with _sched_lock:
        if _sched_state["running"]:
            return {"ok": False, "error": "Schedule already running"}, 409
    if _cloud is None:
        return {"ok": False, "error": "Cloud communicator not connected"}, 503
    blocked = _aavso_research_block_reason("cloud")
    if blocked:
        return {"ok": False, "error": blocked, "aavso_ready": False}, 409
    _manual_plan_start.active = True
    try:
        result = _cloud.force_redeliver_current_plan()
    except Exception:
        logger.exception("schedule resync failed")
        return {"ok": False, "error": "Internal error while resyncing schedule"}, 500
    finally:
        _manual_plan_start.active = False
    # The runner thread is started asynchronously by the plan callback; give it
    # a moment to publish its state before judging whether anything started.
    running, total, phase, sched_err = False, 0, "", None
    for _ in range(30):
        with _sched_lock:
            running = bool(_sched_state.get("running"))
            total = int(_sched_state.get("total") or 0)
            phase = _sched_state.get("current_phase", "")
            sched_err = _sched_state.get("error")
        if running or (total > 0 and not sched_err):
            break
        time.sleep(0.1)
    result = dict(result or {})
    result["schedule_running"] = running
    result["schedule_total"] = total
    result["schedule_phase"] = phase
    plan_items = int(result.get("plan_items") or 0)
    # ``ok`` means a local schedule actually exists. A non-empty cloud plan that
    # was merely *received* is not success: it can be deferred (stand-down,
    # AAVSO preflight, validator reject) and the node then observes nothing.
    started = running or (total > 0 and not sched_err
                          and phase != "blocked_aavso")
    result["ok"] = bool(result.get("ok", True)) and started
    if not result["ok"]:
        if "error" not in result:
            if plan_items <= 0:
                result["error"] = "Cloud has no plan items for this node tonight"
            else:
                result["error"] = (
                    f"Cloud plan ({plan_items} items) was redelivered but no "
                    "local schedule started — check node_logs for the reason "
                    "(stand-down, AAVSO preflight, or plan rejected)"
                )
        return result, 409
    logger.info("Schedule resync from cloud: plan_items=%s running=%s total=%s",
                result.get("plan_items"), running, total)
    return result, 200


@app.route("/api/schedule/resync", methods=["POST"])
def api_schedule_resync():
    """Reload the local schedule runner from the accepted cloud plan.

    Used after cancel leaves the local queue empty while the cloud still has
    tonight's items — without requiring admin_replan (issue #67).
    """
    payload, status = _resync_schedule_from_cloud()
    return jsonify(payload), status


@app.route("/api/standdown", methods=["POST"])
def api_standdown_local():
    """Arm the local stand-down latch (issue #135).

    Blocks schedule / cloud auto-run / imaging handoff / non-force slews until
    POST /api/standdown/rearm (or cloud tonight accept clears the latch).
    """
    data = request.get_json(force=True) or {}
    reason = str(data.get("reason") or "local stand-down").strip()[:300]
    _set_stand_down_latch(reason)
    # Also cancel any running schedule and best-effort abort+park.
    with _sched_lock:
        was_running = _sched_state["running"]
        if was_running:
            _sched_state["cancelled"] = True
    _expose_cancel.set()
    try:
        if _cam is not None:
            _cam.abort_exposure()
    except Exception:
        pass
    try:
        if _tel is not None:
            with _device_lock:
                _tel.park()
    except Exception:
        pass
    # Persist auto_run_plans=false so cloud plans stay idle across restarts.
    if bool(data.get("disable_auto_run", True)):
        try:
            cfg = _load_config()
            cfg.setdefault("cloud", {})["auto_run_plans"] = False
            atomic_write_text("config.yaml", yaml.dump(
                cfg, default_flow_style=False, sort_keys=False, allow_unicode=True))
        except Exception as exc:
            logger.warning("Could not persist auto_run_plans=false: %s", exc)
    return jsonify({
        "ok": True,
        "stood_down": True,
        "reason": reason,
        "schedule_was_running": was_running,
    })


@app.route("/api/standdown/rearm", methods=["POST"])
def api_standdown_rearm():
    """Clear the local stand-down latch so observing can resume (issue #135)."""
    data = request.get_json(force=True) or {}
    _clear_stand_down_latch(reason=str(data.get("reason") or "re-arm")[:200])
    _clear_sched_abort_latch("stand-down re-armed")
    enable_auto = data.get("enable_auto_run")
    if enable_auto is not None:
        try:
            cfg = _load_config()
            cfg.setdefault("cloud", {})["auto_run_plans"] = bool(enable_auto)
            atomic_write_text("config.yaml", yaml.dump(
                cfg, default_flow_style=False, sort_keys=False, allow_unicode=True))
        except Exception as exc:
            logger.warning("Could not persist auto_run_plans: %s", exc)
    # Re-arming only lifts the local hold: it starts no plan (issue #258).
    # Unattended plans still follow tonight's intent from the cloud.
    observing = _tonight_allows_observing()
    return jsonify({
        "ok": True, "stood_down": False,
        "tonight_observing": observing,
        "message": ("Re-armed for directed work. No schedule was started"
                    + ("." if observing else
                       "; cloud plans still wait for tonight to be accepted.")),
    })


@app.route("/api/standdown", methods=["GET"])
def api_standdown_status():
    with _stand_down_latch_lock:
        latched = bool(_stand_down_latch)
        reason = _stand_down_latch_reason
        source = _stand_down_latch_source
    return jsonify({
        "stood_down": latched or (not _tonight_allows_observing()),
        "latch": latched,
        # Issue #258: what armed the latch ("local" or "tonight"), and whether
        # directed slews are refused (only the latch refuses them).
        "latch_source": source or None,
        "directed_work_blocked": latched,
        "tonight_status": _tonight_intent().get("status") or None,
        "reason": reason or (
            (_tonight_intent().get("reason") or "") if not _tonight_allows_observing() else ""
        ),
        "tonight_observing": _tonight_allows_observing(),
    })


@app.route("/api/schedule/run", methods=["POST"])
def api_schedule_run():
    with _sched_lock:
        if _sched_state["running"]:
            return jsonify({"error": "Schedule already running"}), 409
    if _stand_down_latched():
        return jsonify({
            "error": f"Stood down — schedule blocked until re-arm "
                     f"({_stand_down_latch_detail()}) (issue #135)",
            "stood_down": True,
        }), 409
    if not _tonight_allows_observing():
        reason = (_tonight_intent().get("reason")
                  or _tonight_intent().get("status")
                  or "tonight intent says stop")
        return jsonify({
            "error": f"Not observing tonight — {reason}",
            "stood_down": True,
        }), 409
    blocked = _aavso_research_block_reason("manual")
    if blocked:
        return jsonify({"ok": False, "error": blocked, "aavso_ready": False}), 409
    data  = request.get_json(force=True, silent=True) or {}
    items = data.get("items", []) if isinstance(data, dict) else []
    if not items:
        # MCP node_schedule_run posts no body. After a cancel the cloud still
        # has the plan — refill from cloud instead of "No items provided".
        payload, status = _resync_schedule_from_cloud()
        if status == 200:
            payload["refilled_from_cloud"] = True
            return jsonify(payload), 200
        if payload.get("error") and "not connected" not in str(payload.get("error")):
            return jsonify(payload), status
        return jsonify({"error": "No items provided"}), 400

    valid, err = _validate_schedule_items(items)
    if err is not None:
        return jsonify({"error": err}), 400

    _clear_sched_abort_latch("schedule run by an operator")
    threading.Thread(
        target=_run_schedule_bg, args=(valid,),
        daemon=True, name="sched-runner",
    ).start()
    logger.info("Schedule run requested: %d items", len(valid))
    return jsonify({"ok": True})


def _validate_schedule_items(items: list) -> tuple[list, Optional[str]]:
    """Validate + normalize schedule items at the API boundary.

    Returns (normalized_items, None) on success, or ([], error_message) on the
    first invalid item.  Mirrors the bounds enforced by /api/slew so a buggy or
    crafted client can't drive the mount to garbage coordinates.
    """
    if not isinstance(items, list):
        return [], "items must be a list"
    out: list[dict] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return [], f"item {i + 1} is not an object"
        label = item.get("target", f"#{i + 1}")
        try:
            ra        = float(item.get("ra", 0))
            dec       = float(item.get("dec", 0))
            exp_dur   = float(item.get("expDur", 60))
            exp_count = int(item.get("expCount", 1))
            binning   = int(item.get("binning", 1))
        except (TypeError, ValueError):
            return [], f"item '{label}' has non-numeric ra/dec/exposure fields"
        if not (0.0 <= ra < 24.0):
            return [], f"item '{label}': RA must be in [0, 24) hours"
        if not (-90.0 <= dec <= 90.0):
            return [], f"item '{label}': Dec must be in [-90, 90]°"
        if exp_dur <= 0:
            return [], f"item '{label}': exposure duration must be > 0"
        if exp_count < 1:
            return [], f"item '{label}': exposure count must be ≥ 1"
        if binning < 1:
            return [], f"item '{label}': binning must be ≥ 1"
        # Time-series fields: the executor reads these to hold a target for a
        # transit window. They must survive validation or every cloud
        # time-series plan silently degrades to a single-epoch visit.
        obs_mode = str(item.get("observation_mode", "single_epoch") or "single_epoch")
        if obs_mode not in ("single_epoch", "time_series"):
            return [], f"item '{label}': unknown observation_mode '{obs_mode}'"
        try:
            duration_minutes = float(item.get("duration_minutes", 0.0) or 0.0)
        except (TypeError, ValueError):
            return [], f"item '{label}': duration_minutes must be numeric"
        if duration_minutes < 0 or duration_minutes > 12 * 60:
            return [], f"item '{label}': duration_minutes must be in [0, 720]"
        out.append({
            "target": str(item.get("target", "Unknown")),
            "ra": ra, "dec": dec, "expDur": exp_dur,
            "expCount": exp_count, "binning": binning,
            "startTime": str(item.get("startTime", "")),
            "observation_mode": obs_mode,
            "duration_minutes": duration_minutes,
            "filter": str(item.get("filter", "") or ""),
            "notes": str(item.get("notes", "") or ""),
            "item_id": str(item.get("item_id", "") or ""),
            "starts_at_utc": str(item.get("starts_at_utc", "") or ""),
            "latest_start_utc": str(item.get("latest_start_utc", "") or ""),
            "task_type": str(item.get("task_type", "science") or "science"),
            "campaign_id": str(item.get("campaign_id", "") or ""),
            "priority": float(item.get("priority", 0.0) or 0.0),
            "cancellation_generation": int(
                item.get("cancellation_generation", 0) or 0),
        })
    return out, None


@app.route("/api/events", methods=["GET"])
def api_events():
    """Structured reliability events (newest last). ?source=disk reads the
    persisted JSONL (survives restarts); default is the in-memory ring."""
    n = min(int(request.args.get("n", 100)), 1000)
    min_severity = request.args.get("min_severity", "debug")
    if request.args.get("source") == "disk":
        events = _telemetry.load_events_file(n)
    else:
        events = _telemetry.recent(n, min_severity=min_severity)
    return jsonify({"events": events, "counters": _telemetry.counters()})


@app.route("/api/schedule/status", methods=["GET"])
def api_schedule_status():
    with _sched_lock:
        snapshot = dict(_sched_state)
    # "waiting_for_dark" looks the same whether the schedule is genuinely
    # waiting on the sun or stuck behind a blocking commissioning failure
    # (e.g. image ingest not mounted, credentials rejected) that's silently
    # preventing real progress. Surface the actual blocker here so a stalled
    # run at 0/0 frames doesn't look indistinguishable from one just waiting
    # for dusk.
    if (snapshot.get("current_phase") == "waiting_for_dark"
            and snapshot.get("running") and _commissioning is not None):
        blocking = [
            f"{name}: {check.get('detail') or 'failing'}"
            for name, check in (_commissioning.status().get("checks") or {}).items()
            if check.get("blocking") and not check.get("ok")
        ]
        if blocking:
            snapshot["blocked_by"] = blocking
    # Issue #259: say whether unattended plans/interrupts are being held.
    snapshot["abort_latched"] = _sched_abort_latched()
    if snapshot["abort_latched"]:
        with _sched_abort_lock:
            until = _sched_abort_until
        snapshot["abort_held_until"] = (
            datetime.fromtimestamp(until, timezone.utc).isoformat() if until else None)
    with _interrupt_dispatch_lock:
        waiting = _interrupt_dispatch_waiting
    snapshot["interrupts_queued"] = _interrupt_queue.qsize() + waiting
    return jsonify(snapshot)


@app.route("/api/schedule/abort", methods=["DELETE"])
def api_schedule_abort():
    # Issue #259: keep it aborted. Without this a cloud interrupt batch
    # restarted the runner 17 minutes later and took the mount mid-stack.
    # The hold goes on before the cancel, so an unattended runner admitted in
    # between either sees the hold or is cancelled here.
    _set_sched_abort_latch("schedule aborted")
    with _sched_lock:
        was_running = bool(_sched_state["running"])
        if was_running:
            _sched_state["cancelled"] = True
    logger.info("Schedule abort requested")
    with _sched_abort_lock:
        until = _sched_abort_until
    return jsonify({
        "ok": True,
        "schedule_was_running": was_running,
        "held_until": (datetime.fromtimestamp(until, timezone.utc).isoformat()
                       if until else None),
        "message": ("Schedule aborted. Cloud plans and interrupts will not "
                    "start again until you run the schedule "
                    "(node_schedule_run or node_schedule_resync), re-arm after "
                    "a stand-down, or accept tonight again; the hold ends by "
                    "itself at local noon."),
    })


@app.route("/api/history", methods=["GET"])
def api_history():
    raw_limit = request.args.get("limit")
    limit = request.args.get("limit", type=int)
    if raw_limit is not None and (limit is None or limit < 0):
        return jsonify({"error": "limit must be a non-negative integer"}), 400
    include_thumbs = request.args.get("include_thumbs", "").lower() == "true"
    with _img_history_lock:
        images = list(reversed(_img_history))
    if limit is not None:
        images = images[:limit]
    if not include_thumbs:
        images = [{key: value for key, value in entry.items() if key != "thumb"} for entry in images]
    return jsonify({"images": images})


@app.route("/api/history/<img_id>", methods=["GET"])
def api_history_image(img_id: str):
    # Image identifiers are generated locally. Reject path syntax before an
    # identifier is ever used to construct the on-disk cache filename.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", img_id):
        return jsonify({"error": "Image not found"}), 404
    safe_img_id = img_id
    with _img_full_lock:
        b64 = _img_full.get(safe_img_id)
    if not b64:
        # Lazy-load from disk if not in memory cache. safe_img_id is strictly
        # allowlisted above; safe_join is the recognized containment check
        # that keeps the resolved path inside _IMAGES_DIR.
        images_root = _IMAGES_DIR.resolve()
        joined = safe_join(str(images_root), f"{safe_img_id}.png")
        if joined is None:
            return jsonify({"error": "Image not found"}), 404
        disk_path = pathlib.Path(joined)
        if disk_path.exists():
            with open(disk_path, "rb") as _f:
                b64 = base64.b64encode(_f.read()).decode()
            with _img_full_lock:
                _img_full[safe_img_id] = b64
    if not b64:
        return jsonify({"error": "Image not found"}), 404
    return Response(
        base64.b64decode(b64), content_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/api/history/<img_id>/metadata", methods=["PATCH"])
def api_history_patch_metadata(img_id: str):
    data = request.get_json(silent=True) or {}
    allowed = {"target", "exp_dur", "binning", "frame", "total"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        return jsonify({"error": "No valid fields provided"}), 400
    with _img_history_lock:
        for entry in _img_history:
            if entry["id"] == img_id:
                for k, v in updates.items():
                    entry[k] = v
                _save_history_to_disk()
                return jsonify({"ok": True, "entry": entry})
    return jsonify({"error": "Image not found"}), 404


@app.route("/api/geocode", methods=["GET"])
def api_geocode():
    """Resolve a place name to lat/lon using OpenStreetMap Nominatim."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "q parameter required"}), 400
    try:
        import requests as _req
        resp = _req.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": q, "format": "json", "limit": 1},
            headers={"User-Agent": "TheTelescopeNode/1.0"},
            timeout=8,
        )
        results = resp.json()
        if not results:
            return jsonify({"error": f"No results found for '{q}'"}), 404
        r = results[0]
        return jsonify({
            "latitude":    round(float(r["lat"]), 6),
            "longitude":   round(float(r["lon"]), 6),
            "display_name": r.get("display_name", q),
        })
    except Exception as exc:
        logger.exception("Location search failed")
        return jsonify({"error": "Location search failed"}), 500


# ── Entry point ────────────────────────────────────────────────────────────────

_self_updater = None


def _start_self_updater() -> None:
    """Keep a packaged node current without the member reinstalling.

    Only a packaged macOS app updates itself; a source checkout reports "dev"
    and the updater does nothing. Updates install in daylight, never while a
    schedule is running, and restart through launchd's KeepAlive.
    """
    global _self_updater
    try:
        from src.self_update import SelfUpdater

        def _fetch_versions() -> dict:
            return _cloud._get("/api/v1/versions") if _cloud is not None else {}

        def _can_update_now() -> bool:
            if _cloud_state().get("is_dark"):
                return False
            with _sched_lock:
                return not _sched_state.get("running")

        def _restart() -> None:
            logger.warning("Restarting to finish a software update")
            logging.shutdown()
            os._exit(0)  # launchd KeepAlive starts the new version

        _self_updater = SelfUpdater(
            data_dir=_DATA_DIR.resolve(),
            fetch_versions=_fetch_versions,
            can_update_now=_can_update_now,
            request_restart=_restart,
            enabled=lambda: bool((_load_config().get("updates") or {}).get("auto", True)),
        )
        # Start-counting and rollback already ran in main_service, before this
        # module was imported, so a crash during import is still counted.
        logger.info("Self-update: running %s", _self_updater.current)
        _self_updater.start()
    except Exception as exc:
        logger.warning("Self-updater not started: %s", exc)


def launch(port: int = 5173) -> None:
    global _safety_mgr, _image_watcher, _cloud, _commissioning, _supervisor

    import urllib.request

    # Refuse to start a second instance. Flask's app.run() runs in a daemon
    # thread below — if the port is already taken, that bind failure kills
    # the thread silently while the rest of launch() (supervisor, safety
    # manager, cloud comms) keeps going, producing a second process that
    # fights the real instance for the same Alpaca connection and leaves it
    # stuck reporting "can't reach the telescope" even though the server
    # is fine. Fail loudly here instead, before any device connections open.
    import socket as _socket
    try:
        _probe = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _probe.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        _probe.bind(("127.0.0.1", port))
        _probe.close()
    except OSError:
        print(
            f"\n  NODE v1 is already running on port {port}.\n"
            f"  Refusing to start a second instance — running two at once causes "
            f"duplicate connections to your telescope and can leave the dashboard "
            f"stuck reporting it can't connect.\n"
            f"  Quit the other instance first.\n",
            file=sys.__stderr__,
        )
        sys.exit(1)

    cfg = _load_config()
    _control_lock.configure(cfg.get("control_lock"))
    log_cfg = cfg.get("logging", {})
    log_fmt = log_cfg.get("format", "%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handlers: list = [logging.StreamHandler()]
    try:
        from logging.handlers import RotatingFileHandler
        import os
        os.makedirs("logs", exist_ok=True)
        file_handler = RotatingFileHandler(
            "logs/node.log", maxBytes=10 * 1024 * 1024, backupCount=5,
        )
        file_handler.setFormatter(logging.Formatter(log_fmt))
        handlers.append(file_handler)
    except Exception as exc:
        print(f"Could not set up file logging: {exc}")
    logging.basicConfig(
        level=log_cfg.get("level", "INFO"),
        format=log_fmt,
        handlers=handlers,
    )
    logger.info("NODE v1 starting on port %d", port)

    # Prevent the host OS from sleeping during overnight observations
    try:
        from src.sleep_prevention import enable as _sleep_enable
        _sleep_enable()
    except Exception as exc:
        logger.warning("Sleep prevention unavailable: %s", exc)
    _load_history_from_disk()

    _safety_mgr = SafetyManager(config=cfg, on_unsafe=_on_safety_unsafe)
    _safety_mgr.start()

    iw_cfg = cfg.get("image_watcher", {})
    if iw_cfg.get("enabled", False):
        configured_path = iw_cfg.get("watch_path", "")
        # Prefer a Finder/USB volume if it is already there. /Volumes is
        # root-owned so the node cannot create a mount point there; our own
        # guest mount lives under the node data dir.
        existing = seestar_smb.find_existing_share()
        if configured_path and os.path.isdir(configured_path):
            watch_path = seestar_smb.watch_dir(configured_path)
        elif existing:
            watch_path = seestar_smb.watch_dir(existing)
        else:
            watch_path = str(_DATA_DIR / "mounts" / "seestar")
        debounce_delay = float(iw_cfg.get("debounce_delay", 2.0))
        _image_watcher = ImageWatcher(watch_path, _on_new_fits, debounce_delay)
        _image_watcher.start()
        logger.info("Image watcher active: %s", watch_path)
        with _state_lock:
            _state["image_watcher"]["enabled"]    = True
            _state["image_watcher"]["watch_path"] = watch_path

    phot_cfg = cfg.get("photometry", {})
    if phot_cfg.get("enabled", False):
        with _state_lock:
            _state["photometry"]["enabled"] = True
        threading.Thread(target=_phot_worker, daemon=True, name="phot-worker").start()
        logger.info("Photometry pipeline enabled (node_id=%s)", phot_cfg.get("node_id", "?"))

    cloud_cfg = cfg.get("cloud", {})
    if cloud_cfg.get("enabled", False):
        _cloud = CloudCommunicator(
            cfg,
            get_conditions=_cloud_conditions,
            on_plan=_on_cloud_plan,
            on_interrupt=_on_cloud_interrupt,
            get_telescope_specs=_cloud_telescope_specs,
            get_state=_cloud_state,
            on_location=_on_cloud_location,
            on_dry_run=_on_cloud_dry_run,
            on_tonight=_on_cloud_tonight,
        )
        _cloud.start()
        threading.Thread(
            target=_interrupt_dispatcher_loop,
            daemon=True,
            name="interrupt-dispatcher",
        ).start()
        threading.Thread(
            target=_cloud_disconnect_monitor_loop,
            daemon=True,
            name="cloud-disco-monitor",
        ).start()

    # Outside the cloud block: a telescope with no account still needs to be
    # reachable from Claude, and this is the only thing that repairs a config
    # Claude Desktop has overwritten.
    threading.Thread(
        target=_keep_registered_loop,
        daemon=True,
        name="keep-registered",
    ).start()

    def _commission_runtime() -> dict:
        with _state_lock:
            return {
                "telescope_connected": _state["telescope"].get("connected", False),
                "camera_connected": _state["camera"].get("connected", False),
                "image_watcher": dict(_state["image_watcher"]),
                "credential_store_ok": bool(
                    _cloud and _cloud.status.get("credential_store_ok", True)
                ),
                "credential_store_backend": (
                    _cloud.status.get("credential_store_backend")
                    if _cloud else None
                ),
                "credential_store_error": (
                    _cloud.status.get("credential_store_error")
                    if _cloud else None
                ),
            }

    _commissioning = CommissioningManager(
        load_config=_load_config,
        is_registered=lambda: bool(_cloud and _cloud.status.get("registered")),
        runtime_status=_commission_runtime,
        telescope_specs=_cloud_telescope_specs,
        interval_s=float(cfg.get("commissioning", {}).get("interval_s", 10)),
    )
    if cfg.get("commissioning", {}).get("enabled", True):
        _commissioning.start()

    pc_cfg = cfg.get("pier_cam", {})
    if pc_cfg.get("enabled", False):
        _pier_cam_stop.clear()
        threading.Thread(target=_pier_cam_loop, daemon=True, name="pier-cam").start()
        with _state_lock:
            _state["pier_cam"]["enabled"] = True

    # Forward error/critical telemetry to the cloud incident API (best-effort,
    # in a background thread) so failures are diagnosable remotely.
    if _cloud is not None:
        _telemetry.set_forwarder(_cloud.submit_incident)
    _telemetry.event("node_started", severity="info",
                     detail={"version": "node-v1", "port": port,
                             "cloud_enabled": bool(cloud_cfg.get("enabled", False))})

    # Supervisor: headless device reconnect, image-watcher revival, disk
    # health/retention, host-sleep detection.
    def _supervisor_discover():
        alpaca_cfg = _load_config().get("alpaca") or {}
        return discover_servers(
            port=int(alpaca_cfg.get("discovery_port") or 32227),
            timeout=float(alpaca_cfg.get("discovery_timeout") or 8),
            sweep_subnet=True,
        )

    def _supervisor_persist_default(host: str, port: int) -> None:
        from src.config_patch import apply_config_patch
        apply_config_patch(
            {"alpaca": {"default_server": {"address": host, "port": port}}})
        logger.info("Supervisor: default ALPACA server updated to %s:%d", host, port)

    def _supervisor_fetch_identity(host: str, port: int) -> dict:
        from alpaca.discovery import _fetch_device_info
        return _fetch_device_info(host, port)

    _supervisor = NodeSupervisor(
        load_config=_load_config,
        devices_connected=_supervisor_devices_ok,
        connect_default=_supervisor_connect,
        watcher_ok=_supervisor_watcher_ok,
        restart_watcher=_revive_image_watcher,
        discover_servers=_supervisor_discover,
        persist_default_server=_supervisor_persist_default,
        fetch_identity=_supervisor_fetch_identity,
        is_dark=lambda: bool(_cloud_state().get("is_dark")),
        camera_ok=_supervisor_camera_ok,
        reconnect_camera=_supervisor_reconnect_camera,
    )
    _supervisor.start()
    _start_self_updater()

    flask_thread = threading.Thread(
        target=lambda: app.run(
            host="127.0.0.1", port=port, debug=False,
            threaded=True, use_reloader=False,
        ),
        daemon=True,
        name="flask",
    )
    flask_thread.start()

    url = f"http://localhost:{port}"
    for _ in range(20):
        try:
            # Local readiness probe only.
            urllib.request.urlopen(f"{url}/api/status", timeout=0.5)  # nosec B310
            break
        except Exception:
            time.sleep(0.25)

    print(f"\n  NODE v1 running at {url}\n", file=sys.__stdout__)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n  Shutting down.", file=sys.__stdout__)
    finally:
        _pier_cam_stop.set()
        if _cloud is not None:
            _cloud.stop()
        if _commissioning is not None:
            _commissioning.stop()
        if _safety_mgr is not None:
            _safety_mgr.stop()
        if _image_watcher is not None:
            _image_watcher.stop()
        try:
            from src.sleep_prevention import disable as _sleep_disable
            _sleep_disable()
        except Exception:
            pass


if __name__ == "__main__":
    launch()
