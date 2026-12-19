"""
Plate-solve & auto-center for the The Telescope Net node.

This is the closed-loop "goto refinement" the Seestar app does invisibly: after
slewing to a target you capture a frame, plate-solve it to learn where the mount
*actually* pointed, and nudge it until the target lands within a tolerance of the
frame centre.  Without it, alt-az mount pointing error (often several arcmin)
leaves the science target off-centre or out of frame.

Two layers, mirroring autofocus.py:

* ``center_on_target`` — dependency-injected core (``slew_fn``, ``capture_fn``,
  ``solve_fn``) so it can be unit-tested with a synthetic mount and no ASTAP.
* ``solve_image_array`` / ``center_on_target_device`` — wire it to a live
  ALPACA Telescope + Camera, reusing ``photometry._run_astap`` for the solve.

All sky coordinates are handled in **degrees** internally; the telescope slew
callback receives RA in **hours** (the ALPACA convention) and Dec in degrees.
"""

import inspect
import json
import logging
import math
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from .client import AlpacaError
from .telescope import SlewCancelled, is_equipment_moving_error

logger = logging.getLogger(__name__)


class CenteringError(Exception):
    """Raised when auto-centering cannot solve any frame."""


class BlankFrameError(CenteringError):
    """No light reached the sensor, so plate solving would be pointless (#202)."""

    def __init__(self, report: dict):
        super().__init__(f"{report['reason_code']}: {report['message']}")
        self.report = report


class CenteringCancelled(Exception):
    """Raised when auto-centering is aborted via its cancel_check callback."""


class SlewNotStarted(CenteringError):
    """Raised when centering commands a slew and the mount never starts moving.

    Issue #265: a centering run logged its commanded coordinates and
    ``Mount never reported Slewing=True``, but the run carried on and looked
    like it had slewed. The run now fails with the exact command it sent.
    """


def resolve_solver_path(solver: str, configured_path: str) -> str:
    """Resolve a configured solver executable or fail with an actionable error."""
    configured = os.path.expanduser(str(configured_path or "").strip())
    resolved = shutil.which(configured) if configured else None
    if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
        return os.path.abspath(resolved)

    config_key = (
        "photometry.solve_field_path"
        if solver == "astrometry"
        else "photometry.astap_path"
    )
    shown = configured or "<empty>"
    raise CenteringError(
        f"Plate solver is missing or not executable: configured {config_key}="
        f"'{shown}'. Install the solver or set {config_key} to an executable "
        "absolute path (a bare command name must be available on PATH)."
    )



def _is_empty_or_non_json_error(exc: BaseException) -> bool:
    """True for raw json.loads empty-body errors and structured AlpacaError forms."""
    if isinstance(exc, json.JSONDecodeError):
        return True
    msg = str(exc)
    if "Expecting value: line 1 column 1" in msg:
        return True
    low = msg.lower()
    return ("empty alpaca http body" in low
            or "non-json alpaca http body" in low
            or "empty or non-json" in low)


def _centering_json_error(step: str, exc: BaseException) -> "CenteringError":
    """Structured CenteringError for empty/non-JSON device or platesolve bodies."""
    return CenteringError(
        f"{step} failed: empty or non-JSON response at platesolve/ASTAP/ALPACA "
        f"boundary ({exc}). Check ALPACA HTTP bodies (empty replies after slew/"
        f"expose) and ASTAP exit code/stderr — not a raw json.loads message."
    )

@dataclass
class CenterIteration:
    iteration: int
    commanded_ra: float   # deg, what we told the mount to slew to
    commanded_dec: float  # deg
    solved_ra: Optional[float]   # deg, where the frame actually pointed (None=solve failed)
    solved_dec: Optional[float]  # deg
    error_arcmin: Optional[float]  # angular separation from target
    solve_error: Optional[str] = None  # reason the solve failed, e.g. ASTAP's
                                        # own "No solution found!" (issue #79)
    slew_ra_hours: Optional[float] = None  # exactly what was sent to the mount
    slew_dec_deg: Optional[float] = None   # (ALPACA takes RA in hours)


@dataclass
class CenterResult:
    success: bool
    target_ra: float        # deg
    target_dec: float       # deg
    final_ra: Optional[float]   # deg, last solved centre
    final_dec: Optional[float]  # deg
    error_arcmin: Optional[float]
    iterations: list = field(default_factory=list)  # list[CenterIteration]
    message: Optional[str] = None

    def as_dict(self) -> dict:
        def _r(v, n=5):
            return round(v, n) if v is not None else None
        # Every angle carries its unit in the key name (issue #265: a bare
        # "commanded_ra": 34.45 could be hours or degrees, and an operator
        # could not tell whether centering commanded the wrong one).
        return {
            "success": self.success,
            "target_ra_deg": _r(self.target_ra),
            "target_dec_deg": _r(self.target_dec),
            "target_ra_hours": _r(self.target_ra / 15.0),
            "final_ra_deg": _r(self.final_ra),
            "final_dec_deg": _r(self.final_dec),
            "final_ra_hours": _r(None if self.final_ra is None else self.final_ra / 15.0),
            "error_arcmin": _r(self.error_arcmin, 3),
            "message": self.message,
            "iterations": [
                {
                    "iteration": it.iteration,
                    "commanded_ra_deg": _r(it.commanded_ra),
                    "commanded_dec_deg": _r(it.commanded_dec),
                    "slew_ra_hours": _r(it.slew_ra_hours),
                    "slew_dec_deg": _r(it.slew_dec_deg),
                    "solved_ra_deg": _r(it.solved_ra),
                    "solved_dec_deg": _r(it.solved_dec),
                    "solved_ra_hours": _r(
                        None if it.solved_ra is None else it.solved_ra / 15.0),
                    "error_arcmin": _r(it.error_arcmin, 3),
                    "solve_error": it.solve_error,
                }
                for it in self.iterations
            ],
        }


def angular_separation_arcmin(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle separation between two RA/Dec points (all degrees) in arcminutes."""
    r1, d1 = math.radians(ra1), math.radians(dec1)
    r2, d2 = math.radians(ra2), math.radians(dec2)
    # Vincenty formula — stable for small separations (haversine loses precision
    # near zero from the 1 - cos cancellation; auto-centering lives near zero).
    dra = r2 - r1
    sin_d = math.sin(dra)
    cos_d = math.cos(dra)
    num = math.sqrt(
        (math.cos(d2) * sin_d) ** 2
        + (math.cos(d1) * math.sin(d2) - math.sin(d1) * math.cos(d2) * cos_d) ** 2
    )
    den = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * cos_d
    return math.degrees(math.atan2(num, den)) * 60.0


def center_on_target(
    slew_fn: Callable[[float, float], None],
    capture_fn: Callable[[], object],
    solve_fn: Callable[[object, float, float], Optional[tuple]],
    target_ra: float,
    target_dec: float,
    *,
    tolerance_arcmin: float = 3.0,
    max_iterations: int = 4,
    settle_s: float = 2.0,
    max_correction_deg: float = 5.0,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[Callable[[CenterIteration], None]] = None,
    sync_fn: Optional[Callable[[float, float], None]] = None,
) -> CenterResult:
    """
    Iteratively slew → solve → correct until the target is within tolerance.

    slew_fn(ra_hours, dec_deg) – blocking slew to commanded coordinates.
    capture_fn()               – returns an image (passed straight to solve_fn).
    solve_fn(image, ra_deg, dec_deg) – plate-solve the image with an RA/Dec hint;
                                 returns the frame-centre (ra_deg, dec_deg) the
                                 mount actually pointed at, or None on failure.
    target_ra / target_dec     – desired frame centre, in **degrees**.
    tolerance_arcmin           – stop once the centre is within this of target.
    max_iterations             – give up after this many solve attempts.
    max_correction_deg         – per-step correction clamp for solved misses up
                                 to this size (guards a near-target refinement
                                 against a small mis-solve). A solved miss
                                 LARGER than this is corrected in full in one
                                 step, without sync (issue #263: a constant
                                 ~9-19 deg pointing-model error must be
                                 recoverable on the default no-sync device
                                 path). Exposure: a wild mis-solve above this
                                 size can command a large slew; each such slew
                                 is plate-solved again before success.
    cancel_check()             – polled each iteration; True raises CenteringCancelled.
    progress_cb(iteration)     – called after each iteration with a CenterIteration.
    sync_fn(ra_hours, dec_deg) – optional mount sync. Used once, when the solved
                                 error exceeds max_correction_deg (issue #148).

    Returns a CenterResult (success flag + per-iteration trace). Raises
    CenteringError only if *no* iteration produced a solve.
    """
    if max_iterations < 1:
        raise ValueError("max_iterations must be >= 1")

    # Commanded position starts at the target; each correction assumes the mount's
    # pointing error is roughly constant in commanded-space, so
    #   commanded_next = commanded + (target - solved).
    commanded_ra = target_ra
    commanded_dec = target_dec
    iterations: list[CenterIteration] = []
    any_solved = False
    last_solved: Optional[tuple] = None
    last_error: Optional[float] = None
    last_solve_error: Optional[str] = None
    synced = False
    sync_refused = False  # a refused sync keeps later steps unclamped
    # Secant (Broyden) model of where the mount really points near the
    # target, solved ~= prev_solved + jac @ (commanded - prev_commanded).
    # It starts as "a constant offset" (identity) and learns how the error
    # changes as the mount moves, as it does for an alt-az mount with a bad
    # level or north reference, whose RA/Dec error is not constant.
    jac = [[1.0, 0.0], [0.0, 1.0]]
    prev_pair: Optional[tuple] = None    # ((cmd_ra, cmd_dec), (sol_ra, sol_dec))

    def _check_cancel():
        if cancel_check is not None and cancel_check():
            raise CenteringCancelled("Auto-centering cancelled")

    for i in range(1, max_iterations + 1):
        _check_cancel()
        # Log the command actually sent, with units (issue #265).  RA is
        # converted to hours here because that is what ALPACA takes.
        slew_ra_hours, slew_dec_deg = commanded_ra / 15.0, commanded_dec
        logger.info(
            "Centering iteration %d/%d — commanded RA=%.5f° Dec=%.5f°; "
            "slew command RA=%.5f h Dec=%.5f°",
            i, max_iterations, commanded_ra, commanded_dec,
            slew_ra_hours, slew_dec_deg,
        )
        try:
            slew_fn(slew_ra_hours, slew_dec_deg)  # RA deg → hours for ALPACA
        except Exception as exc:
            if _is_empty_or_non_json_error(exc):
                raise _centering_json_error("Slew", exc) from exc
            if isinstance(exc, (AlpacaError, TimeoutError)):
                raise CenteringError(f"Auto-centering slew failed: {exc}") from exc
            raise
        if settle_s > 0:
            time.sleep(settle_s)

        _check_cancel()
        try:
            image = capture_fn()
        except Exception as exc:
            if _is_empty_or_non_json_error(exc):
                raise _centering_json_error("Capture", exc) from exc
            # e.g. Seestar 1035 (no image available) -- issue #148.
            if isinstance(exc, (AlpacaError, TimeoutError)):
                raise CenteringError(f"Auto-centering capture failed: {exc}") from exc
            raise
        # Hint the solver with where the mount should be pointing, not where
        # it was told to go: after an offset correction those differ by the
        # whole pointing error, which puts a 10° hinted solve out of reach
        # and every frame through the slow wide fallback (issue #148).
        hint_ra, hint_dec = _predict_pointing(
            jac, prev_pair, commanded_ra, commanded_dec)
        try:
            solved = solve_fn(image, hint_ra, hint_dec)
        except TypeError as exc:
            # A bad/renamed keyword arg here means the caller and the solver
            # module disagree on the plate-solve call signature (e.g. an
            # installed build that predates a solver_path rename) — surface
            # it as an actionable error instead of an opaque crash.
            raise CenteringError(
                f"Plate solver invocation failed ({exc}). This usually means "
                "the installed NodeAgent build is out of sync with its solver "
                "module — reinstall/update the app and try again."
            ) from exc
        except Exception as exc:
            # Empty ASTAP stdout / non-JSON platesolve output / HTTP empty body
            # must not surface as raw json.loads "Expecting value..." (issue #59).
            if _is_empty_or_non_json_error(exc):
                raise _centering_json_error("Plate solve/ASTAP", exc) from exc
            raise

        if solved is None:
            # solve_image_array (ASTAP/astrometry.net backed) records the
            # specific failure reason — e.g. ASTAP's own "No solution
            # found!" — in this module-level slot so it can flow through to
            # the centering status/error field instead of a generic
            # "plate solve failed" (issue #79). Injected solve_fn callables
            # used by tests never touch it, so it stays None there.
            last_solve_error = _LAST_SOLVE_ERROR
            detail = f" ({last_solve_error})" if last_solve_error else ""
            logger.warning("Centering iteration %d: plate solve failed%s", i, detail)
            it = CenterIteration(i, commanded_ra, commanded_dec, None, None, None,
                                 solve_error=last_solve_error,
                                 slew_ra_hours=slew_ra_hours,
                                 slew_dec_deg=slew_dec_deg)
            iterations.append(it)
            if progress_cb:
                _safe_progress(progress_cb, it)
            continue

        any_solved = True
        solved_ra, solved_dec = float(solved[0]), float(solved[1])
        last_solved = (solved_ra, solved_dec)
        error = angular_separation_arcmin(target_ra, target_dec, solved_ra, solved_dec)
        last_error = error
        it = CenterIteration(i, commanded_ra, commanded_dec, solved_ra, solved_dec, error,
                             slew_ra_hours=slew_ra_hours,
                             slew_dec_deg=slew_dec_deg)
        iterations.append(it)
        if progress_cb:
            _safe_progress(progress_cb, it)

        logger.info("Centering iteration %d: solved RA=%.5f° Dec=%.5f° — error %.2f′",
                    i, solved_ra, solved_dec, error)

        if error <= tolerance_arcmin:
            logger.info("Target centered within %.2f′ (tolerance %.2f′) after %d iteration(s)",
                        error, tolerance_arcmin, i)
            return CenterResult(True, target_ra, target_dec, solved_ra, solved_dec,
                                error, iterations)

        # Stop when the last correction (or sync) left the mount farther from
        # the target: the mount or a solve is not behaving as measured, so
        # another goto would be a guess (issue #348). A rise within the
        # tolerance is goto and solve jitter, not divergence.
        if len(iterations) >= 2:
            previous_error = next(
                (prev.error_arcmin for prev in reversed(iterations[:-1])
                 if prev.error_arcmin is not None), None)
            if (previous_error is not None
                    and error > previous_error + tolerance_arcmin):
                message = (
                    f"Centering stopped because the pointing error increased "
                    f"from {previous_error:.1f}′ to {error:.1f}′ after the "
                    "last correction."
                )
                logger.warning(message)
                return CenterResult(False, target_ra, target_dec, solved_ra,
                                    solved_dec, error, iterations, message)

        # A miss this large means the mount's idea of the sky is wrong; nudging
        # in clamped steps cannot recover it. Sync to the solved position and
        # command the real target again (issue #148).
        if sync_fn is not None and not synced and error > max_correction_deg * 60.0:
            synced = True
            try:
                logger.warning(
                    "Mount sync requested after a %.2f° plate-solve pointing error — "
                    "syncing mount coordinates to RA=%.5f° Dec=%.5f°",
                    error / 60.0, solved_ra, solved_dec)
                sync_fn(solved_ra / 15.0, solved_dec)
                logger.warning(
                    "Mount sync command completed for RA=%.5f° Dec=%.5f°; "
                    "the next plate solve will verify the resulting pointing",
                    solved_ra, solved_dec)
                commanded_ra, commanded_dec = target_ra, target_dec
                # The mount's model just changed, so what it did before the
                # sync says nothing about what it does now.
                jac = [[1.0, 0.0], [0.0, 1.0]]
                prev_pair = None
                continue
            except Exception as exc:
                sync_refused = True
                logger.warning("Mount sync failed (%s) — correcting by offset", exc)

        # Apply correction in commanded-space: command_next = command + step,
        # where jac @ step = target - solved. RA and Dec are both in degrees
        # here; the mount takes RA in degrees too, so no cos(dec) scaling is
        # needed — that would amplify corrections at high declination and
        # cause divergence.
        if prev_pair is not None:
            jac = _broyden_update(jac, prev_pair, (commanded_ra, commanded_dec),
                                  (solved_ra, solved_dec))
        prev_pair = ((commanded_ra, commanded_dec), (solved_ra, solved_dec))
        d_dec = target_dec - solved_dec
        # Wrap RA delta into [-180, 180] so a target near 0h/24h corrects the short way.
        d_ra = _wrap180(target_ra - solved_ra)
        step = _secant_step(jac, d_ra, d_dec)
        if step is None:
            jac = [[1.0, 0.0], [0.0, 1.0]]    # a bad solve taught it nonsense
        else:
            d_ra, d_dec = step
        if not sync_refused and error <= max_correction_deg * 60.0:
            # The clamp bounds the step's size ON THE SKY. An RA step in raw
            # degrees spans only cos(dec) of that on the sky, so near the pole
            # a legitimate small correction can exceed max_correction_deg in
            # RA; scale the RA limit so it does not stall convergence.
            cos_dec = max(math.cos(math.radians(solved_dec)), 1e-3)
            ra_limit = min(180.0, max_correction_deg / cos_dec)
            d_ra = _clamp(d_ra, -ra_limit, ra_limit)
            d_dec = _clamp(d_dec, -max_correction_deg, max_correction_deg)
        commanded_ra = (commanded_ra + d_ra) % 360.0
        commanded_dec = _clamp(commanded_dec + d_dec, -90.0, 90.0)

    if not any_solved:
        detail = f" Last solver error: {last_solve_error}" if last_solve_error else ""
        raise CenteringError(
            "Auto-centering failed: no frame could be plate-solved. Check ASTAP is "
            "installed, the star database covers this field, and the exposure shows stars."
            + detail
        )

    final_ra, final_dec = (last_solved if last_solved else (None, None))
    logger.warning("Auto-centering did not reach tolerance in %d iterations "
                   "(last error %.2f′)", max_iterations, last_error or float("nan"))
    return CenterResult(False, target_ra, target_dec, final_ra, final_dec,
                        last_error, iterations)


# Reason the most recent solve_image_array() call failed, if any (e.g. ASTAP's
# own "No solution found!"). Auto-centering runs one solve at a time on a
# single background thread, so a plain module global is sufficient here —
# center_on_target reads it right after solve_fn returns None. See issue #79.
_LAST_SOLVE_ERROR: Optional[str] = None


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _wrap180(d: float) -> float:
    return (d + 180.0) % 360.0 - 180.0


# A move shorter than this says more about noise and drift than about how the
# pointing error changes, so it does not update the secant model.
_SECANT_MIN_MOVE_DEG = 0.1


def _predict_pointing(jac, prev_pair, cmd_ra: float, cmd_dec: float) -> tuple:
    """Where a goto to (cmd_ra, cmd_dec) should land, from the last solve."""
    if prev_pair is None:
        return cmd_ra, cmd_dec
    (p_ra, p_dec), (s_ra, s_dec) = prev_pair
    d_ra, d_dec = _wrap180(cmd_ra - p_ra), cmd_dec - p_dec
    ra = (s_ra + jac[0][0] * d_ra + jac[0][1] * d_dec) % 360.0
    dec = _clamp(s_dec + jac[1][0] * d_ra + jac[1][1] * d_dec, -90.0, 90.0)
    return ra, dec


def _broyden_update(jac, prev_pair, cmd: tuple, solved: tuple):
    """Fold the latest (commanded, solved) pair into the secant model."""
    (p_ra, p_dec), (ps_ra, ps_dec) = prev_pair
    dc = (_wrap180(cmd[0] - p_ra), cmd[1] - p_dec)
    norm2 = dc[0] ** 2 + dc[1] ** 2
    if norm2 < _SECANT_MIN_MOVE_DEG ** 2:
        return jac
    ds = (_wrap180(solved[0] - ps_ra), solved[1] - ps_dec)
    r0 = ds[0] - (jac[0][0] * dc[0] + jac[0][1] * dc[1])
    r1 = ds[1] - (jac[1][0] * dc[0] + jac[1][1] * dc[1])
    new = [[jac[0][0] + r0 * dc[0] / norm2, jac[0][1] + r0 * dc[1] / norm2],
           [jac[1][0] + r1 * dc[0] / norm2, jac[1][1] + r1 * dc[1] / norm2]]
    if all(math.isfinite(v) for row in new for v in row):
        return new
    return [[1.0, 0.0], [0.0, 1.0]]


def _secant_step(jac, d_ra: float, d_dec: float) -> Optional[tuple]:
    """Solve jac @ step = (d_ra, d_dec). None when the model is near-singular
    or asks for a much longer move than the miss itself, which only a bad
    solve would teach it; the caller then takes the plain offset step."""
    det = jac[0][0] * jac[1][1] - jac[0][1] * jac[1][0]
    if abs(det) > 0.2:
        s_ra = (jac[1][1] * d_ra - jac[0][1] * d_dec) / det
        s_dec = (-jac[1][0] * d_ra + jac[0][0] * d_dec) / det
        if (math.isfinite(s_ra) and math.isfinite(s_dec)
                and math.hypot(s_ra, s_dec) <= 2.0 * math.hypot(d_ra, d_dec) + 0.1):
            return s_ra, s_dec
    return None


def _safe_progress(cb, it):
    try:
        cb(it)
    except Exception:
        logger.debug("progress_cb raised", exc_info=True)


# ── ASTAP-backed solve of an in-memory image array ────────────────────────────

def solve_image_array(
    image_array,
    ra_deg: float,
    dec_deg: float,
    solver: str = "astrometry",
    solver_path: Optional[str] = None,
    search_radius: float = 10.0,
    pixel_scale: Optional[float] = None,
    *,
    astap_path: Optional[str] = None,
    bayer: bool = False,
) -> Optional[tuple]:
    """
    Plate-solve an ALPACA image array and return its frame-centre (ra_deg, dec_deg).

    solver        – "astrometry" (Astrometry.net) or "astap"
    solver_path   – path to solve-field or astap binary
    astap_path    – deprecated alias for solver_path; accepted so mixed
                    NodeAgent / platesolve builds cannot raise TypeError
                    (issue #51 / unexpected keyword argument astap_path)
    search_radius – search radius in degrees
    pixel_scale   – arcsec/px hint (speeds up astrometry.net solve)
    bayer         – the image is a raw colour mosaic; tag it BAYERPAT so the
                    ASTAP path solves its luminance, not the checkerboard (#262)
    """
    global _LAST_SOLVE_ERROR
    _LAST_SOLVE_ERROR = None

    if solver_path is None:
        solver_path = astap_path or ("astap" if solver != "astrometry" else "solve-field")
    elif astap_path and solver_path == "solve-field" and solver != "astrometry":
        solver_path = astap_path
    import numpy as np
    from astropy.io import fits
    from astropy.wcs import WCS
    from src.photometry import _run_astrometry_net, _run_astap
    try:
        from src.photometry import astap_priority, ASTAP_INTERACTIVE
    except ImportError:  # mixed builds: no arbiter → plain call
        astap_priority = None

    data = np.asarray(image_array, dtype=np.float32)
    if data.ndim == 3:
        data = data[0]
    if data.ndim != 2:
        logger.error("solve_image_array: expected 2-D image, got shape %s", data.shape)
        return None
    data = data.T  # ALPACA column-major → row-major

    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".fits", prefix="bs_solve_")
        os.close(fd)
        hdu = fits.PrimaryHDU(data=data)
        if bayer:
            hdu.header["BAYERPAT"] = "CFA"
        hdu.writeto(tmp_path, overwrite=True)

        if solver == "astrometry":
            ok = _run_astrometry_net(tmp_path, ra_deg, dec_deg,
                                     solver_path, search_radius, pixel_scale)
        else:
            # Same -fov hint the photometry path passes (issue #207).
            hint = ({"fov_deg": data.shape[0] * float(pixel_scale) / 3600.0}
                    if pixel_scale else {})
            # Centering is interactive: it jumps any queued photometry solve
            # even when called from the photometry worker (SNR-collapse
            # recenter) — Starfront 2026-09-26 Error 1279 under backlog.
            if astap_priority is not None:
                with astap_priority(ASTAP_INTERACTIVE):
                    astap_result = _run_astap(tmp_path, ra_deg, dec_deg,
                                              solver_path, search_radius, **hint)
            else:
                astap_result = _run_astap(tmp_path, ra_deg, dec_deg,
                                          solver_path, search_radius, **hint)
            ok = bool(astap_result)
            if not ok:
                _LAST_SOLVE_ERROR = getattr(astap_result, "message", None)

        if not ok:
            return None

        with fits.open(tmp_path, memmap=False, ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            ny, nx = data.shape
            wcs = WCS(hdr, naxis=2)
            sky = wcs.pixel_to_world((nx + 1) / 2.0 - 1.0, (ny + 1) / 2.0 - 1.0)
            return float(sky.ra.deg), float(sky.dec.deg)
    except json.JSONDecodeError as exc:
        # Should be rare (ASTAP is not JSON), but if a solver/helper parses JSON
        # and gets an empty body, raise so center_on_target can wrap CenteringError.
        logger.error(
            "solve_image_array: empty/non-JSON platesolve body (json: %s)", exc
        )
        raise
    except Exception as exc:
        logger.error("solve_image_array failed: %s", exc)
        return None
    finally:
        for ext in ("", ".ini", ".wcs"):
            p = (tmp_path or "") + ext if ext else tmp_path
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


# How long centering waits for a moving mount to stop before its goto.
MOUNT_STILL_TIMEOUT_S = 180.0


def _accepts_kwarg(device, method: str, kwarg: str) -> bool:
    """True when device.method takes *kwarg* (looks through lock proxies)."""
    target = getattr(device, "_target", device)
    fn = getattr(target, method, None)
    if fn is None:
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _wait_mount_still(telescope, cancel_check=None,
                      timeout: float = MOUNT_STILL_TIMEOUT_S,
                      poll_interval: float = 1.0) -> None:
    """Block until the mount reports Slewing=False (issue #264).

    Cancellable. A mount that keeps moving past *timeout* ends the run with a
    clear reason instead of a goto the driver would refuse anyway. A driver
    that cannot report Slewing is not waited on.
    """
    deadline = time.monotonic() + timeout
    logged = False
    while True:
        if cancel_check is not None and cancel_check():
            raise CenteringCancelled("Auto-centering cancelled")
        try:
            moving = telescope.is_slewing() is True
        except Exception as exc:  # noqa: BLE001 - unknown state: don't block
            logger.debug("Could not read Slewing before centering goto: %s", exc)
            return
        if not moving:
            return
        if time.monotonic() >= deadline:
            raise CenteringError(
                f"Auto-centering stopped: the mount was still moving after "
                f"{timeout:.0f}s, so its goto could not be sent.")
        if not logged:
            logger.info("Mount is still moving — waiting before the centering goto")
            logged = True
        time.sleep(poll_interval)


def center_on_target_device(
    telescope,
    camera,
    target_ra: float,
    target_dec: float,
    *,
    exposure_s: float = 3.0,
    tolerance_arcmin: float = 3.0,
    max_iterations: int = 4,
    settle_s: float = 2.0,
    solver: str = "astrometry",
    solver_path: Optional[str] = None,
    search_radius: float = 10.0,
    fallback_search_radius: float = 60.0,
    pixel_scale: Optional[float] = None,
    readout_timeout: float = 60.0,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[Callable[[CenterIteration], None]] = None,
    astap_path: Optional[str] = None,
    sync_on_large_error: bool = False,
) -> CenterResult:
    """
    Run the auto-centering loop against live ALPACA Telescope + Camera wrappers.

    target_ra / target_dec are in **degrees**.
    solver / solver_path – passed through to solve_image_array.
    astap_path – deprecated alias for solver_path (issue #51).
    """
    if solver_path is None:
        solver_path = astap_path or ("astap" if solver != "astrometry" else "solve-field")
    elif astap_path and solver_path == "solve-field" and solver != "astrometry":
        solver_path = astap_path
    solver_path = resolve_solver_path(solver, solver_path)

    slew_kw = ({"cancel_check": cancel_check}
               if cancel_check is not None
               and _accepts_kwarg(telescope, "slew_to_coordinates", "cancel_check")
               else {})

    def _goto(ra_hours: float, dec_deg: float):
        # Issue #264: a run started while the mount was still moving failed at
        # once with Seestar 1279 equipment_is_moving. Wait for the mount to
        # stop first, and if the driver still says it is moving, wait and
        # send the goto once more.
        _wait_mount_still(telescope, cancel_check)
        try:
            return telescope.slew_to_coordinates(ra_hours, dec_deg, **slew_kw)
        except Exception as exc:
            if isinstance(exc, SlewCancelled):
                raise CenteringCancelled("Auto-centering cancelled during slew") from exc
            if not is_equipment_moving_error(exc):
                raise
            logger.warning("Goto refused while the mount is moving (%s) — "
                           "waiting for it to stop and sending it once more", exc)
        _wait_mount_still(telescope, cancel_check)
        try:
            return telescope.slew_to_coordinates(ra_hours, dec_deg, **slew_kw)
        except SlewCancelled as exc:
            raise CenteringCancelled("Auto-centering cancelled during slew") from exc

    def slew_fn(ra_hours: float, dec_deg: float) -> None:
        # Issue #265: slew_to_coordinates returns False when the mount never
        # reported Slewing=True and did not move. End the run with the exact
        # command instead of exposing a frame the mount never went to.
        started = _goto(ra_hours, dec_deg)
        quiet_error = None
        if started is False:
            # Read this slew's own endpoint now rather than a value shared
            # across slews, so another move cannot decide this one.
            try:
                quiet_error = angular_separation_arcmin(
                    float(telescope.ra()) * 15.0, float(telescope.dec()),
                    ra_hours * 15.0, dec_deg)
            except Exception:
                quiet_error = None
        if (started is False and isinstance(quiet_error, (int, float))
                and quiet_error <= tolerance_arcmin):
            # Already inside the centering tolerance by the mount's own
            # reading: the next plate solve verifies the actual field.
            logger.info(
                "Slew made no visible adjustment; mount reports %.2f' from the "
                "command (tolerance %.2f') -- verifying by plate solve",
                quiet_error, tolerance_arcmin)
            started = True
        if started is False:
            raise SlewNotStarted(
                f"Slew did not start: commanded RA={ra_hours:.5f} h "
                f"({ra_hours * 15.0:.5f}°) Dec={dec_deg:.5f}°, but the mount "
                f"never reported Slewing=True and did not move."
            )

    def capture_fn():
        # A manual exposure leaves its binning on the camera; the -fov hint
        # assumes the unbinned plate scale.
        if hasattr(camera, "set_binning"):
            try:
                camera.set_binning(1)
            except Exception as exc:
                logger.warning("Could not reset binning for centering: %s", exc)
        camera.expose(exposure_s, readout_timeout=readout_timeout, cancel_check=cancel_check)
        image = camera.image_array()
        from src.blank_frame import inspect_frame
        from src.telescope_specs import camera_number
        blank = inspect_frame(image, exposure_s=exposure_s,
                              full_scale=camera_number(camera, "maxadu"))
        if blank:
            raise BlankFrameError(blank)
        return image

    try:
        from src.telescope_specs import is_bayer_camera
        bayer = bool(is_bayer_camera(camera))
    except Exception as exc:
        logger.debug("Could not read camera sensor type: %s", exc)
        bayer = False
    # Only pass the flag when set, so a solve_image_array from an older build
    # (or a test double) without the keyword keeps working.
    bayer_kw = {"bayer": True} if bayer else {}

    def solve_fn(image, ra_deg, dec_deg):
        solved = solve_image_array(image, ra_deg, dec_deg,
                                   solver=solver, solver_path=solver_path,
                                   search_radius=search_radius, pixel_scale=pixel_scale,
                                   **bayer_kw)
        # The hint is useless when the mount is far off: search wider (issue
        # #148). A timeout is not retried -- a wider search is only slower.
        if (solved is None and fallback_search_radius > search_radius
                and "timed out" not in str(_LAST_SOLVE_ERROR or "").lower()
                and not (cancel_check and cancel_check())):
            logger.warning("Hinted solve failed — retrying with %.0f° radius",
                           fallback_search_radius)
            solved = solve_image_array(image, ra_deg, dec_deg,
                                       solver=solver, solver_path=solver_path,
                                       search_radius=fallback_search_radius,
                                       pixel_scale=pixel_scale, **bayer_kw)
        return solved

    return center_on_target(
        slew_fn, capture_fn, solve_fn, target_ra, target_dec,
        tolerance_arcmin=tolerance_arcmin,
        max_iterations=max_iterations,
        settle_s=settle_s,
        cancel_check=cancel_check,
        progress_cb=progress_cb,
        # Sync changes the mount's coordinate frame. Require explicit opt-in
        # in centering config; offset correction is the safe default.
        sync_fn=(getattr(telescope, "sync_to_coordinates", None)
                 if sync_on_large_error else None),
    )
