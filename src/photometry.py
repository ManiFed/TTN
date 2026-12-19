#!/usr/bin/env python3
"""
Local photometry pipeline — Layer 5 in the The Telescope Net architecture.

Given a FITS file from the Seestar, produces a calibrated differential
photometry measurement suitable for AAVSO submission.

Public API
----------
    from photometry import run_pipeline, run_pipeline_ex
    result = run_pipeline(fits_path, config)              # returns dict or None
    result, rejection = run_pipeline_ex(fits_path, config)
    # rejection is a machine-readable record ({stage, reason_code, message,
    # detail}) explaining why a frame produced no measurement; None on success.

Output dict (matches AAVSO Extended File Format fields)
-------------------------------------------------------
    {
        "target_name":      "SN2025abc",
        "bjd":              2460500.1234,   # BJD_TDB, mid-exposure
        "hjd":              2460500.1226,   # HJD_UTC, same instant (AAVSO reporting)
        "magnitude":        13.42,
        "uncertainty":      0.08,
        "filter":           "CV",
        "airmass":          1.34,
        "fwhm":             3.2,         # pixels
        "snr":              45.0,
        "comparison_stars": 7,           # used in the final zero-point ensemble
        "quality_flag":     "good",      # good / acceptable / poor
        "quality_reasons":  [...],       # machine-readable gate results ([] when good)
        "node_id":          "node_042",
        "zero_point":       22.41,
        "zp_scatter":       0.03,
        "fits_file":        "image.fits",
        "sky_mag":          19.2,        # sky surface brightness, mag/arcsec²
        "provenance":       {...},       # full audit block: comparison stars +
                                         # catalogs + rejection reasons, aperture
                                         # geometry, WCS source, time provenance,
                                         # saturation check, pipeline version
    }
"""

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Optional

import numpy as np
from astropy.coordinates import AltAz, EarthLocation, SkyCoord
from astropy.io import fits
from astropy.time import Time
from astropy.wcs import WCS, FITSFixedWarning
import astropy.units as u
from .solver_path import resolve_solver
from .astap_db import coverage_warning, find_databases
import warnings

warnings.filterwarnings("ignore", category=FITSFixedWarning)

from src.blank_frame import inspect_frame

logger = logging.getLogger("photometry")

# Re-centring passes after the first, wide centroid box (see Step 5a).
_CENTROID_REFINE_PASSES = 3


# Version stamp recorded in every measurement's provenance block, so a stored
# measurement can always be traced to the algorithm that produced it.
PIPELINE_VERSION = "1.2.3"


# ── Public entry point ─────────────────────────────────────────────────────────

def run_pipeline(fits_path: str, config: dict) -> Optional[dict]:
    """
    Run the full photometry pipeline on a single FITS file.

    The target identity (name, RA, Dec) is read from the FITS header first,
    then optionally overridden by config["photometry"]["target"].

    Returns a measurement dict on success, None on unrecoverable failure.
    Callers that need to know *why* a frame was rejected should use
    run_pipeline_ex(), which additionally returns a machine-readable
    rejection record.
    """
    result, _rej = run_pipeline_ex(fits_path, config)
    return result


def _rejection(stage: str, reason_code: str, message: str,
               fits_path: str = "", target_name: str = "", **detail) -> dict:
    """Machine-readable record of why a frame produced no measurement."""
    return {
        "rejected":    True,
        "stage":       stage,
        "reason_code": reason_code,
        "message":     message,
        "fits_file":   os.path.basename(fits_path) if fits_path else "",
        "target_name": target_name,
        "detail":      detail,
    }


def _mount_sync_hint(solved_center: dict, offset_deg: Optional[float]) -> str:
    """How to recover pointing from a solved frame (issue #339)."""
    if not solved_center:
        return ""
    # Above 15 degrees /api/telescope/sync needs the explicit override.
    large = ", allow_large_offset=true" if (offset_deg or 0) > 15.0 else ""
    return (f". If the target coordinates are right and the mount has not moved "
            f"since this frame, correct it with node_mount_sync("
            f"ra_hours={solved_center['solved_ra_hours']}, "
            f"dec_deg={solved_center['solved_dec_deg']}, confirm=true{large})")


def _solved_orientation(wcs, x: float, y: float) -> dict:
    """Field rotation, pixel scale and parity of a solved frame at (x, y).

    ``field_rotation_deg`` is the sky position angle (east of north) of the
    direction in which the FITS row number (+y) increases. ``mirrored`` is
    False when +x lies 90 degrees west of +y (sky as seen), True when east.
    """
    center, along_x, along_y = (wcs.pixel_to_world(px, py).icrs
                                for px, py in ((x, y), (x + 1, y), (x, y + 1)))
    pa_x = center.position_angle(along_x).deg
    pa_y = center.position_angle(along_y).deg
    scale = (center.separation(along_x).arcsec
             + center.separation(along_y).arcsec) / 2.0
    return {"field_rotation_deg": round(float(pa_y), 2) % 360.0,
            "pixel_scale_arcsec": round(float(scale), 3),
            "mirrored": bool((pa_x - pa_y) % 360.0 < 180.0)}


def run_pipeline_ex(fits_path: str, config: dict) -> tuple:
    """
    Run the full photometry pipeline on a single FITS file.

    Returns (measurement, rejection):
        measurement  – dict on success (see module docstring), else None
        rejection    – None on success, else a dict with stage / reason_code /
                       message / detail explaining exactly why the frame was
                       rejected.  Every rejection path emits one of these, so
                       frame-level rejections are auditable rather than
                       log-only.
    """
    t0 = time.monotonic()
    # Fill any unset photometry params from the telescope spec catalog (pixel
    # scale, field radius, magnitude limits, read noise, FWHM fallback, …).
    # Idempotent and explicit-config-wins, so a fully-specified config (e.g. the
    # Seestar S50 in config.yaml) is left exactly as-is.
    try:
        from src.telescope_specs import enrich_config_with_telescope
        config = enrich_config_with_telescope(config)
    except Exception as exc:
        logger.debug("Telescope enrichment skipped: %s", exc)
    phot_cfg = config.get("photometry", {})
    node_id = phot_cfg.get("node_id", "node_unknown")
    filter_name = phot_cfg.get("filter_name", "CV")

    # ── Load FITS ──────────────────────────────────────────────────────────────
    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            header = dict(hdul[0].header)
            data = np.array(hdul[0].data, dtype=np.float32)
    except Exception as exc:
        logger.error("Cannot open FITS %s: %s", fits_path, exc)
        return None, _rejection("load", "fits_unreadable", str(exc), fits_path)

    # The frame's own FILTER header (schedule item or selected wheel slot)
    # outranks the node-wide default, so a filter change is never reported
    # under the configured band.
    hdr_filter = str(header.get("FILTER") or "").strip()
    if hdr_filter:
        from src.calibration_identity import resolve_band
        _resolved = resolve_band(phot_cfg, hdr_filter)
        if _resolved is None:
            from src.calibration_identity import unsupported_filter_message
            msg = unsupported_filter_message(phot_cfg, hdr_filter)
            logger.error("%s: %s", os.path.basename(fits_path), msg)
            return None, _rejection("frame", "unsupported_filter", msg, fits_path,
                                str(header.get("OBJECT", "")).strip(),
                                filter=hdr_filter, reported_as=None)
        filter_name = _resolved[0][:8]
        if filter_name.lower() != hdr_filter.lower():
            logger.info("%s: filter slot '%s' is measured and reported as %s",
                        os.path.basename(fits_path), hdr_filter, filter_name)

    if data is None or data.size == 0:
        logger.error("FITS file has no image data: %s", fits_path)
        return None, _rejection("load", "no_image_data",
                                "FITS file has no image data", fits_path)

    # Collapse one-shot-colour cubes to a 2-D luminance image by averaging the
    # colour planes.  Taking a single plane (the old behaviour took plane 0 = the
    # red channel) measures the target in a bandpass far from the Johnson V of the
    # comparison stars, injecting a systematic colour error into the zero point.
    # Averaging the planes matches the luminance image the live stacker builds.
    if data.ndim == 3:
        caxis = int(np.argmin(data.shape))   # colour axis is the shortest one
        data = data.mean(axis=caxis)
    if data.ndim != 2:
        logger.error("Unexpected data shape %s in %s", data.shape, fits_path)
        return None, _rejection("load", "bad_data_shape",
                                f"unexpected data shape {data.shape}", fits_path,
                                shape=list(data.shape))

    # Colour sensors: never measure the raw mosaic.
    full_scale = header.get("SATURATE")
    raw_data = data
    bayer_smoothed = False
    if data.ndim == 2 and header.get("BAYERPAT"):
        from src.telescope_specs import bayer_luminance
        data = bayer_luminance(data, full_scale)
        bayer_smoothed = True

    # ── Reject non-science frames ──────────────────────────────────────────────
    image_type = str(header.get("IMAGETYP", "LIGHT")).strip().upper()
    if image_type not in ("LIGHT", "LIGHT FRAME", ""):
        logger.info("Skipping non-LIGHT frame (IMAGETYP=%s): %s",
                    image_type, os.path.basename(fits_path))
        return None, _rejection("frame_type", "non_light_frame",
                                f"IMAGETYP={image_type} is not a light frame",
                                fits_path, imagetyp=image_type)

    # ── Blank frame (issue #202) ───────────────────────────────────────────────
    # Checked before plate solving so it is not reported as an ASTAP failure.
    # Without EXPTIME a starless frame could just be too short to judge.
    exposure_s = header.get("EXPTIME")
    blank = (inspect_frame(raw_data, exposure_s=exposure_s,
                           full_scale=full_scale)
             if exposure_s is not None else None)
    if blank:
        logger.error("%s: %s", os.path.basename(fits_path), blank["message"])
        return None, _rejection(
            "frame", blank["reason_code"], blank["message"], fits_path,
            str(header.get("OBJECT", "")).strip(),
            filter=str(header.get("FILTER", "")).strip() or None,
            **{k: blank[k] for k in
               ("median", "p999", "star_count", "hot_pixel_count")})

    # ── Detector gain ──────────────────────────────────────────────────────────
    # Priority: FITS header EGAIN/CCDGAIN (camera-reported) > config > default
    hdr_gain = header.get("EGAIN") or header.get("CCDGAIN")
    if hdr_gain is not None:
        gain = float(hdr_gain)
        logger.debug("Gain from FITS header: %.3f e⁻/ADU", gain)
    else:
        gain = float(phot_cfg.get("gain", 1.0))

    # ── Extract target identity ────────────────────────────────────────────────
    target_name = str(header.get("OBJECT", "")).strip()
    header_ra   = header.get("RA")    # degrees (FITS standard)
    header_dec  = header.get("DEC")   # degrees

    # Config / MCP override (manual expose OBJECT is often "Manual RA …";
    # callers can force a VSX name or AUID via photometry.target.name/auid
    # so VSP gets a real star id — issues #89 / #79).
    tgt_cfg = phot_cfg.get("target", {}) or {}
    # A *standing* config target (left over from an earlier session, e.g. T CrB)
    # must never hijack a frame whose header names a real, different object
    # (issue #193). Only per-frame overrides (``_explicit``) or frames with an
    # empty / placeholder OBJECT may use it.
    _cfg_names = {str(tgt_cfg.get(k) or "").strip().casefold()
                  for k in ("name", "auid")} - {""}
    _hdr_obj = target_name.strip()
    if (_cfg_names and not tgt_cfg.get("_explicit") and _hdr_obj
            and not _hdr_obj.casefold().startswith("manual")
            and _hdr_obj.casefold() not in _cfg_names):
        logger.warning(
            "Ignoring stale config photometry.target %r: FITS OBJECT=%r (issue #193)",
            tgt_cfg.get("name") or tgt_cfg.get("auid"), _hdr_obj)
        tgt_cfg = {}
    elif (_cfg_names and not tgt_cfg.get("_explicit")
          and _hdr_obj.casefold() not in _cfg_names):
        # A placeholder OBJECT ("Manual RA 23.7322h") pointed far from the
        # standing target is some other field, not a miss of that target
        # (Starfront 2026-12-15: a test frame at RA 356° was photometered as
        # T CrB and an empty-field recenter tried to slew there).
        sep = _standing_target_separation(tgt_cfg, header_ra, header_dec)
        if sep is not None and sep > _STANDING_TARGET_MAX_SEP_DEG:
            logger.warning(
                "Ignoring config photometry.target %r: frame %r points %.1f° away",
                tgt_cfg.get("name") or tgt_cfg.get("auid"), _hdr_obj or "", sep)
            tgt_cfg = {}
    override_name = str(tgt_cfg.get("name") or "").strip()
    override_auid = str(tgt_cfg.get("auid") or "").strip()
    has_target_override = bool(override_name or override_auid)
    if override_name:
        if target_name and target_name != override_name:
            logger.info(
                "Target name override: FITS OBJECT=%r → config name=%r",
                target_name, override_name,
            )
        target_name = override_name
    elif override_auid:
        if target_name and target_name != override_auid:
            logger.info(
                "Target AUID override: FITS OBJECT=%r → config auid=%r",
                target_name, override_auid,
            )
        target_name = override_auid
    def _coord(value):
        # Header RA/DEC may be non-numeric (e.g. sexagesimal strings from other
        # capture software); treat unparseable values as missing so the frame
        # gets a clean rejection record instead of crashing the pipeline.
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    ra_deg  = _coord(tgt_cfg["ra_deg"])  if tgt_cfg.get("ra_deg")  is not None else _coord(header_ra)
    dec_deg = _coord(tgt_cfg["dec_deg"]) if tgt_cfg.get("dec_deg") is not None else _coord(header_dec)

    if not target_name:
        logger.warning("No target name in FITS header or config — skipping")
        return None, _rejection("target", "no_target_name",
                                "no OBJECT in FITS header and no config target",
                                fits_path)
    if ra_deg is None or dec_deg is None:
        logger.warning("No RA/Dec for target '%s' — skipping", target_name)
        return None, _rejection("target", "no_target_coords",
                                "no RA/Dec in FITS header or config",
                                fits_path, target_name)

    logger.info("Pipeline start: %s  RA=%.4f°  Dec=%.4f°  file=%s",
                target_name, ra_deg, dec_deg, os.path.basename(fits_path))

    # ── Step 1: Ensure WCS ────────────────────────────────────────────────────
    # An accurate WCS on *this* stack is what makes the comparison-star
    # cross-match (Step 4) land on the right pixels. The Seestar writes an
    # onboard WCS, but its alt-az astrometry can be off by tens of arcsec; with
    # force_plate_solve enabled we re-solve every stack from scratch (preferably
    # with Astrometry.net's blind solver) to eliminate that error entirely.
    solver           = str(phot_cfg.get("solver", "astap")).strip().lower()
    astap_path       = phot_cfg.get("astap_path", "astap")
    solve_field_path = phot_cfg.get("solve_field_path", "solve-field")
    search_radius    = float(phot_cfg.get("astap_search_radius", 10))
    pixel_scale      = phot_cfg.get("pixel_scale")  # arcsec/px, optional scale hint
    force_solve      = bool(phot_cfg.get("force_plate_solve", False))
    wcs_source = _ensure_wcs(
        fits_path, ra_deg, dec_deg,
        pointing=(_coord(header_ra), _coord(header_dec)),
        solver=solver,
        astap_path=astap_path,
        solve_field_path=solve_field_path,
        search_radius=search_radius,
        pixel_scale=pixel_scale,
        force=force_solve,
    )
    if not wcs_source:
        detail = dict(_LAST_WCS_ENSURE) if isinstance(_LAST_WCS_ENSURE, dict) else {}
        msg = detail.get("astap_message") or "no WCS available and plate solve failed"
        logger.error("Plate solve failed — cannot proceed without WCS (%s)", msg)
        return None, _rejection(
            "wcs", "plate_solve_failed",
            str(msg)[:300],
            fits_path, target_name, solver=solver,
            astap_timed_out=bool(detail.get("astap_timed_out")),
            astap_message=detail.get("astap_message"),
        )

    # Reload header after potential ASTAP / pointing-WCS update.
    # Require a celestial WCS — non-celestial CRVAL+CD (empty CTYPE) is what
    # produced Starfront wcs_transform_failed (1 vs 2 world inputs).
    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            header = dict(hdul[0].header)
            wcs = _wcs_from_header(hdul[0].header)
    except Exception as exc:
        logger.error("Cannot reload WCS from %s: %s", fits_path, exc)
        return None, _rejection("wcs", "wcs_reload_failed", str(exc),
                                fits_path, target_name)
    if wcs is None:
        logger.error("Reloaded WCS is missing or non-celestial — cannot transform SkyCoord")
        return None, _rejection(
            "wcs", "wcs_transform_failed",
            "Number of world inputs (1) does not match expected (2) "
            "(non-celestial / incomplete WCS; CTYPE RA/Dec required)",
            fits_path, target_name, wcs_source=wcs_source,
        )

    # ── Step 2: Confirm target is in the image field ──────────────────────────
    h, w = data.shape
    target_sky = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
    try:
        tx, ty = _world_to_pixel_sky(wcs, target_sky)
    except Exception as exc:
        logger.error("WCS world_to_pixel failed: %s", exc)
        return None, _rejection("wcs", "wcs_transform_failed", str(exc),
                                fits_path, target_name)

    margin = 20  # pixels — target must be this far from edges for reliable photometry
    target_on_frame = (margin <= tx < w - margin and margin <= ty < h - margin)
    pointing_offset_deg = None
    solved_center = {}
    if not target_on_frame:
        try:
            image_center = wcs.pixel_to_world(w / 2.0, h / 2.0)
            pointing_offset_deg = float(target_sky.separation(image_center).deg)
            center = image_center.icrs
            solved_center = {"solved_ra_hours": round(float(center.ra.hour), 5),
                             "solved_dec_deg": round(float(center.dec.deg), 5),
                             **_solved_orientation(wcs, w / 2.0, h / 2.0)}
        except Exception as exc:
            logger.debug("Could not compare target with solved image center: %s", exc)
    # A pointing-derived WCS only reflects the FITS header, not a
    # measured sky position. Do not diagnose it as a mount-model error.
    pointing_model_off = (wcs_source in {"solved_astrometry", "solved_astap"}
                          and pointing_offset_deg is not None
                          and pointing_offset_deg >= 1.0)
    if not pointing_model_off:
        # A header-derived centre was never measured: don't offer it for a sync.
        solved_center = {}
    recovery = _mount_sync_hint(solved_center, pointing_offset_deg)
    if not target_on_frame:
        if pointing_model_off:
            logger.error(
                "Pointing model off: plate-solved frame center is %.2f° from "
                "target %s; verify the target coordinates and mount pointing model",
                pointing_offset_deg, target_name)
        else:
            logger.warning("Target %s is outside image bounds or too close to edge "
                           "(x=%.1f y=%.1f in %dx%d image)", target_name, tx, ty, w, h)
        # With an explicit name/AUID override + fallback/pointing WCS (ASTAP
        # often fails on Starfront), still query VSP so comps are attempted
        # before we give up — issue #79. Without an override, abort as before.
        if not has_target_override:
            reason_code = "pointing_model_off" if pointing_model_off else "target_off_frame"
            message = (
                f"Pointing model off: solved frame center is {pointing_offset_deg:.2f}° "
                f"from the requested target; verify target coordinates and mount pointing model{recovery}"
                if pointing_model_off else "target outside frame or within edge margin"
            )
            return None, _rejection("field", reason_code, message,
                                    fits_path, target_name,
                                    x_px=round(tx, 1), y_px=round(ty, 1),
                                    width=w, height=h, margin=margin,
                                    wcs_source=wcs_source, **solved_center,
                                    pointing_offset_deg=(round(pointing_offset_deg, 3)
                                                         if pointing_offset_deg is not None else None))

    logger.debug("Target pixel: x=%.1f  y=%.1f", tx, ty)

    # ── Step 3: Estimate FWHM ─────────────────────────────────────────────────
    fwhm_fallback = float(phot_cfg.get("fwhm_fallback_px", 4.0))
    fwhm_px = _estimate_fwhm(data, fallback_px=fwhm_fallback)
    logger.info("FWHM estimate: %.2f px", fwhm_px)

    # Aperture geometry
    ap_factor   = float(phot_cfg.get("aperture_factor",  2.5))
    ann_inner_f = float(phot_cfg.get("annulus_inner",    4.0))
    ann_outer_f = float(phot_cfg.get("annulus_outer",    6.0))
    ap_r    = max(3.0, fwhm_px * ap_factor)
    ann_in  = max(ap_r + 1.0, fwhm_px * ann_inner_f)
    ann_out = max(ann_in + 3.0, fwhm_px * ann_outer_f)

    # ── Step 4: Get comparison stars ──────────────────────────────────────────
    field_radius_deg = float(phot_cfg.get("field_radius", 0.5))
    # Clamp to short-axis half-FOV when plate scale is known so catalog queries
    # do not prefer off-frame VSP stars over APASS/Gaia fallthrough.
    try:
        scale_as = float(phot_cfg.get("pixel_scale") or 0.0) or 0.0
        if scale_as <= 0 and wcs is not None:
            scale_as = float(_wcs_pixel_scale(wcs) or 0.0)
        if scale_as > 0 and h > 0 and w > 0:
            short_half = 0.5 * min(h, w) * scale_as / 3600.0
            if short_half > 0 and field_radius_deg > short_half:
                logger.info(
                    "Clamping field_radius %.3f° → short-axis half-FOV %.3f°",
                    field_radius_deg, short_half)
                field_radius_deg = short_half
    except Exception as exc:
        logger.debug("field_radius short-axis clamp skipped: %s", exc)
    mag_limit        = float(phot_cfg.get("mag_limit") or 15.0)
    mag_min          = float(phot_cfg.get("mag_min") or 10.0)  # skip bright/saturated stars

    # Catalog chain, queried in order and accumulated until we have enough.
    # AAVSO sequence stars are best (curated V mags) but sparse; APASS and ATLAS
    # reach several magnitudes fainter and stay dense even at high declination
    # (e.g. Dec ≈ +73°, where Tycho-2/AAVSO coverage thins out), so they fill in
    # the 10–20 matches that broadband differential photometry wants.
    catalogs     = phot_cfg.get("comparison_catalogs", ["aavso", "apass", "gaia"])
    target_count = int(phot_cfg.get("comparison_target_count", 8))
    # Prefer AUID for VSP star= when both name and AUID are configured — VSP
    # accepts either, and AUID avoids Manual-RA / alias confusion (#79/#89).
    vsp_id = override_auid or target_name
    vsp_timeout_s = float(phot_cfg.get("vsp_timeout_s", 60) or 60)
    if vsp_timeout_s <= 0:
        vsp_timeout_s = 60.0
    comp_stars = _gather_comparison_stars(
        vsp_id, ra_deg, dec_deg, field_radius_deg, mag_limit,
        catalogs, target_count,
        comparison_star_file=str(phot_cfg.get("comparison_star_file", "") or ""),
        vsp_timeout_s=vsp_timeout_s,
    )

    if not target_on_frame:
        # Override path: VSP/comps were attempted; now abort honestly.
        reason_code = "pointing_model_off" if pointing_model_off else "target_off_frame"
        message = (
            f"Pointing model off: solved frame center is {pointing_offset_deg:.2f}° "
            f"from the requested target; verify target coordinates and mount pointing model{recovery}"
            if pointing_model_off else
            "target outside frame or within edge margin "
            "(VSP/comps queried via target override before abort)"
        )
        return None, _rejection(
            "field", reason_code, message,
            fits_path, target_name,
            x_px=round(tx, 1), y_px=round(ty, 1),
            width=w, height=h, margin=margin,
            pointing_offset_deg=(round(pointing_offset_deg, 3)
                                 if pointing_offset_deg is not None else None),
            wcs_source=wcs_source, **solved_center,
            n_comp_candidates=len(comp_stars),
            vsp_id=vsp_id,
            override_auid=override_auid or None,
            ra_deg=ra_deg, dec_deg=dec_deg,
        )

    if not comp_stars:
        logger.error("No comparison stars found in field")
        return None, _rejection("comp_stars", "no_comparison_stars",
                                "no comparison stars returned by any catalog",
                                fits_path, target_name,
                                catalogs=[str(c) for c in catalogs],
                                wcs_source=wcs_source,
                                vsp_id=vsp_id,
                                ra_deg=ra_deg, dec_deg=dec_deg)

    # Filter to stars within the image frame
    comp_in_field = []
    for cs in comp_stars:
        try:
            sky = SkyCoord(ra=cs["ra_deg"] * u.deg, dec=cs["dec_deg"] * u.deg)
            cx, cy = _world_to_pixel_sky(wcs, sky)
        except Exception:
            continue
        if margin <= cx < w - margin and margin <= cy < h - margin:
            cs = dict(cs)
            cs["x_px"] = cx
            cs["y_px"] = cy
            if cs.get("mag_v", 99) >= mag_min:
                comp_in_field.append(cs)
            else:
                logger.debug("Skipping comp star V=%.2f (brighter than mag_min=%.1f — likely saturated)",
                             cs.get("mag_v", 0), mag_min)

    logger.info("Comparison stars in field: %d / %d", len(comp_in_field), len(comp_stars))
    if len(comp_in_field) < 2:
        logger.error("Too few comparison stars in image field (%d)", len(comp_in_field))
        return None, _rejection("comp_stars", "too_few_comparison_stars",
                                "fewer than 2 comparison stars land in the frame",
                                fits_path, target_name,
                                n_in_field=len(comp_in_field),
                                n_candidates=len(comp_stars),
                                wcs_source=wcs_source,
                                vsp_id=vsp_id,
                                ra_deg=ra_deg, dec_deg=dec_deg)

    # ── Step 5a: Centroid-refine positions onto actual source peaks ───────────
    # The pointing-WCS can be off by tens of pixels; snap each position to the
    # nearest source centroid before measuring flux, so the aperture is centred.
    from photutils.centroids import centroid_sources
    from astropy.stats import sigma_clipped_stats as _scs

    _, bkg_med, bkg_std = _scs(data, sigma=3.0)
    bkg_sub = data - bkg_med
    # A plate-solved WCS already puts every star within a pixel or so, so the
    # wide search box is only for a pointing or header WCS. With a solve, a
    # 31 px box lets a catalog star's centroid slide onto a brighter
    # neighbour, and that comparison star then reports the neighbour's flux:
    # one such star moved the zero point by several magnitudes (sim flow
    # test, Dec 2026). So keep the box small and refuse a large move.
    wcs_solved = isinstance(wcs_source, str) and wcs_source.startswith("solved")
    if wcs_solved:
        search_r = int(max(4, round(2 * fwhm_px)))
        max_shift = max(2.0, float(fwhm_px))
    else:
        # Only the box limits the move here, as before: a pointing WCS can be
        # off diagonally by up to the box corner.
        search_r = int(max(15, fwhm_px * 3))
        max_shift = math.inf
    # The box the re-centring passes use: about a PSF either side of the star.
    fine_r = int(max(4, round(2 * fwhm_px)))
    peak_threshold = 5.0 * bkg_std   # a real source must rise this far above sky

    raw_positions = [(tx, ty)] + [(cs["x_px"], cs["y_px"]) for cs in comp_in_field]
    refined = []
    # (dx, dy) each position moved to reach a real source, or None when no
    # source was found near it -- the evidence a pointing WCS is right (#269).
    snaps: list = []
    for rx, ry in raw_positions:
        try:
            cx_arr, cy_arr = centroid_sources(
                bkg_sub, rx, ry,
                box_size=2 * search_r + 1,
            )
            cx, cy = float(np.atleast_1d(cx_arr)[0]), float(np.atleast_1d(cy_arr)[0])
            # One centre-of-mass pass over a wide box mostly measures the box:
            # sky noise across ~1000 pixels drags the answer toward the box
            # centre, up to a pixel off for a star 11 px out, and the aperture
            # then loses flux (0.16 mag in the diagonal-offset validation
            # test). Re-centre a small box on the answer until it settles.
            for _ in range(_CENTROID_REFINE_PASSES):
                if not (math.isfinite(cx) and math.isfinite(cy)):
                    break
                fx_arr, fy_arr = centroid_sources(
                    bkg_sub, cx, cy, box_size=2 * fine_r + 1,
                )
                fx, fy = float(np.atleast_1d(fx_arr)[0]), float(np.atleast_1d(fy_arr)[0])
                if not (math.isfinite(fx) and math.isfinite(fy)):
                    break
                settled = math.hypot(fx - cx, fy - cy) < 0.01
                cx, cy = fx, fy
                if settled:
                    break
            dx, dy = cx - rx, cy - ry
            if abs(dx) > search_r or abs(dy) > search_r:
                raise ValueError("centroid drifted out of search box")
            if math.hypot(dx, dy) > max_shift:
                raise ValueError(f"centroid moved {math.hypot(dx, dy):.1f} px from a solved position")
            # Guard against the centroid snapping onto noise or a hot pixel: the
            # local peak around the refined position must be a significant source.
            # If not, keep the WCS position rather than measure a phantom star.
            iy, ix = int(round(cy)), int(round(cx))
            y0, y1 = max(0, iy - 3), min(data.shape[0], iy + 4)
            x0, x1 = max(0, ix - 3), min(data.shape[1], ix + 4)
            local_peak = float(bkg_sub[y0:y1, x0:x1].max()) if (y1 > y0 and x1 > x0) else 0.0
            if local_peak < peak_threshold:
                raise ValueError(f"no significant source at centroid (peak {local_peak:.1f} < {peak_threshold:.1f})")
            refined.append((float(cx), float(cy)))
            snaps.append((float(cx) - rx, float(cy) - ry))
        except Exception as exc:
            logger.debug("Centroid refinement failed for (%.1f, %.1f): %s", rx, ry, exc)
            refined.append((rx, ry))  # fall back to WCS position
            snaps.append(None)

    if wcs_source == "pointing":
        untrusted = _pointing_wcs_untrusted(snaps, fwhm_px)
        if untrusted is not None:
            logger.warning("Pointing-only WCS cannot be trusted on %s: %s",
                           os.path.basename(fits_path), untrusted["why"])
            return None, _rejection(
                "wcs", "pointing_wcs_untrusted",
                "pointing-only WCS cannot be trusted: the plate solve failed "
                f"and {untrusted['why']}, so the apertures would measure the "
                "wrong pixels",
                fits_path, target_name,
                wcs_source=wcs_source,
                target_found=untrusted["target_found"],
                comps_found=untrusted["comps_found"],
                comps_in_field=len(snaps) - 1,
                shift_spread_px=untrusted.get("spread_px"),
                astap_message=(_LAST_WCS_ENSURE or {}).get("astap_message"),
                astap_timed_out=bool((_LAST_WCS_ENSURE or {}).get("astap_timed_out")))

    tx_r, ty_r = refined[0]
    logger.info(
        "Target centroid: WCS (%.1f, %.1f) → refined (%.1f, %.1f) Δ=(%.1f, %.1f)",
        tx, ty, tx_r, ty_r, tx_r - tx, ty_r - ty,
    )
    tx, ty = tx_r, ty_r

    # ── Step 5: Aperture photometry ───────────────────────────────────────────
    positions = refined
    read_noise = float(phot_cfg.get("read_noise", header.get("RDNOISE", 5.0)))
    fluxes, flux_errors = _aperture_photometry(data, positions, ap_r, ann_in, ann_out, read_noise, gain,
                                               bayer_smoothed=bayer_smoothed)
    if fluxes is None:
        logger.error("Aperture photometry failed")
        return None, _rejection("photometry", "aperture_photometry_failed",
                                "photutils aperture photometry raised",
                                fits_path, target_name)

    target_flux      = fluxes[0]
    target_flux_err  = flux_errors[0]
    comp_fluxes      = fluxes[1:]
    comp_flux_errors = flux_errors[1:]

    if target_flux <= 0:
        n_stars, nearest_offset = _target_field_sources(
            bkg_sub, bkg_std, fwhm_px, tx, ty,
        )
        reason = "nonpositive_target_flux"
        message = "background-subtracted target flux is not positive"
        if nearest_offset is not None and nearest_offset > ap_r:
            reason = "target_not_at_wcs"
            message = "Stars were detected in the frame, but none inside the target aperture"
        if wcs_source == "pointing":
            message += " (using pointing-based WCS because the plate solve failed)"
        logger.warning("%s (flux %.1f, n_stars=%s, nearest_star_offset_px=%s)",
                       message, target_flux, n_stars, nearest_offset)
        return None, _rejection("photometry", reason, message,
                                fits_path, target_name,
                                target_flux=round(float(target_flux), 2),
                                n_stars=n_stars,
                                nearest_star_offset_px=(
                                    round(nearest_offset, 2) if nearest_offset is not None else None
                                ),
                                wcs_source=wcs_source,
                                astap_message=(_LAST_WCS_ENSURE or {}).get("astap_message"),
                                astap_timed_out=bool((_LAST_WCS_ENSURE or {}).get("astap_timed_out")))

    # ── Step 5b: Saturation check ─────────────────────────────────────────────
    # A clipped PSF core biases the aperture sum faint, and the catalog cannot
    # warn us (mag_min is only a proxy).  Check the actual peak pixel around
    # every measured position against the detector's usable full-scale value.
    sat_adu = float(phot_cfg.get("saturation_adu") or 60000)
    if full_scale:  # a 12- or 14-bit camera clips far below the 16-bit default
        from src.telescope_specs import SATURATION_FRACTION
        sat_adu = min(sat_adu, SATURATION_FRACTION * float(full_scale))
    peak_r  = max(3, int(round(fwhm_px)))

    def _local_peak(px_x: float, px_y: float) -> float:
        ix, iy = int(round(px_x)), int(round(px_y))
        y0, y1 = max(0, iy - peak_r), min(h, iy + peak_r + 1)
        x0, x1 = max(0, ix - peak_r), min(w, ix + peak_r + 1)
        if y1 <= y0 or x1 <= x0:
            return 0.0
        return float(data[y0:y1, x0:x1].max())

    peaks = [_local_peak(x, y) for (x, y) in refined]
    blend_details = [
        _bright_neighbour_details(
            data, x, y, fwhm_px, float(bkg_med), float(bkg_std),
            flux_fraction=float(phot_cfg.get("blend_flux_fraction", 0.20)),
            separation_fwhm=float(phot_cfg.get("blend_separation_fwhm", 1.25)),
        )
        for (x, y) in refined
    ]
    blend_flags = [detail is not None for detail in blend_details]
    target_peak_adu  = peaks[0]
    target_saturated = target_peak_adu >= sat_adu
    target_blended = blend_flags[0]
    if target_saturated:
        logger.warning("Target peak %.0f ADU ≥ saturation limit %.0f ADU — "
                       "magnitude will be biased faint; flagging poor",
                       target_peak_adu, sat_adu)

    # ── Step 6: Differential photometry ──────────────────────────────────────
    def instr_mag(flux: float) -> float:
        return -2.5 * math.log10(max(flux, 1e-10))

    target_instr = instr_mag(target_flux)
    zero_points, zp_weights = [], []
    comp_audit: list = []      # one provenance entry per in-field comp star
    min_comp_snr = float(phot_cfg.get("comp_snr_min", 5.0))
    zp_audit_idx: list = []    # comp_audit index for each zero_points entry

    for i, cs in enumerate(comp_in_field):
        entry = {
            "auid":     cs.get("auid", ""),
            "source":   cs.get("source", ""),
            "ra_deg":   round(float(cs["ra_deg"]), 6),
            "dec_deg":  round(float(cs["dec_deg"]), 6),
            "cat_mag":  cs.get("mag_v"),
            "cat_err":  cs.get("mag_err"),
            "x_px":     round(float(refined[i + 1][0]), 2),
            "y_px":     round(float(refined[i + 1][1]), 2),
            "peak_adu": round(peaks[i + 1], 1),
            "blended":  blend_flags[i + 1],
            "blend_neighbour": blend_details[i + 1],
            "flux":     round(float(comp_fluxes[i]), 2),
            "used":     False,
            "reject_reason": None,
        }
        comp_audit.append(entry)

        if peaks[i + 1] >= sat_adu:
            entry["reject_reason"] = "saturated"
            logger.info("Comp star %s peak %.0f ADU ≥ %.0f — excluded from ensemble",
                        entry["auid"] or entry["source"], peaks[i + 1], sat_adu)
            continue
        if blend_flags[i + 1]:
            entry["reject_reason"] = "bright_neighbour"
            logger.info("Comp star %s has a bright nearby source — excluded from ensemble",
                        entry["auid"] or entry["source"])
            continue
        if comp_fluxes[i] <= 0:
            entry["reject_reason"] = "nonpositive_flux"
            continue
        # A comparison star that is not actually detected (cloud, wrong WCS,
        # too faint) leaves only noise in the aperture. Its "zero point" can be
        # magnitudes off, which is what produced ±3 mag measurements.
        if (comp_flux_errors[i] > 0
                and comp_fluxes[i] / comp_flux_errors[i] < min_comp_snr):
            entry["reject_reason"] = "low_snr"
            continue
        ref_mag = cs.get("mag_v")
        if ref_mag is None:
            entry["reject_reason"] = "no_catalog_magnitude"
            continue
        zp = ref_mag - instr_mag(comp_fluxes[i])
        if comp_flux_errors[i] > 0:
            sigma_instr = 1.0857 * (comp_flux_errors[i] / comp_fluxes[i])
        else:
            sigma_instr = 0.05
        # The per-star ZP uncertainty is the instrumental (Poisson) error in
        # quadrature with the *catalog* uncertainty on the reference magnitude.
        # Without the catalog term a noisy Gaia G→V star (mag_err up to ~0.2)
        # would be weighted the same as a curated AAVSO sequence star (~0.01),
        # biasing the ensemble zero point toward the less reliable catalog.
        cat_err  = float(cs.get("mag_err") or 0.05)
        sigma_zp = math.sqrt(sigma_instr ** 2 + cat_err ** 2)
        weight   = 1.0 / max(sigma_zp ** 2, 1e-6)
        entry["zp"] = round(zp, 4)
        entry["used"] = True
        zero_points.append(zp)
        zp_weights.append(weight)
        zp_audit_idx.append(len(comp_audit) - 1)

    if not zero_points:
        # No comparison star visible at all usually means the wrong field, so
        # this one is routed to recenter+retry (EMPTY_FIELD_REASON_CODES).
        if any(e["reject_reason"] == "low_snr" for e in comp_audit):
            return None, _rejection(
                "zero_point", "comparison_stars_undetected",
                "no comparison star was clearly detected",
                fits_path, target_name, comparison_stars=comp_audit)
        logger.error("Could not compute zero point — no valid comparison stars with known magnitudes")
        return None, _rejection("zero_point", "no_zero_point",
                                "no usable comparison stars with catalog magnitudes",
                                fits_path, target_name,
                                comparison_stars=comp_audit)

    zp_arr  = np.array(zero_points)
    w_arr   = np.array(zp_weights)

    # Sigma-clip the ZP ensemble to remove outliers (saturated / variable comp stars).
    if len(zp_arr) >= 3:
        from astropy.stats import sigma_clip as _sigma_clip
        masked = _sigma_clip(zp_arr, sigma=2.5, maxiters=5)
        good   = ~masked.mask
        n_clipped = int(np.sum(masked.mask))
        if n_clipped:
            logger.info("ZP sigma-clip: removed %d outlier(s) from %d comp stars", n_clipped, len(zp_arr))
        for j, keep in enumerate(good):
            if not keep:
                comp_audit[zp_audit_idx[j]]["used"] = False
                comp_audit[zp_audit_idx[j]]["reject_reason"] = "zp_sigma_clipped"
        zp_arr = zp_arr[good]
        w_arr  = w_arr[good]

    zero_point = float(np.average(zp_arr, weights=w_arr))
    # Robust scatter: plain std is inflated by a single bad/blended comp under
    # high airmass (Starfront T CrB zp_scatter fail with SNR 13 — issue #136).
    # Use the lesser of sample std and MAD×1.4826 so outliers that survived
    # sigma-clip do not hard-fail an otherwise usable frame.
    if len(zp_arr) > 1:
        std_sc = float(np.std(zp_arr))
        med = float(np.median(zp_arr))
        mad = float(np.median(np.abs(zp_arr - med)))
        mad_sc = 1.4826 * mad if mad > 0 else std_sc
        zp_scatter = float(min(std_sc, mad_sc)) if mad > 0 else std_sc
    else:
        zp_scatter = 0.05

    # Past this the comparison stars disagree so badly that the magnitude means
    # nothing, so report no measurement rather than a "poor" one.
    zp_reject = float(phot_cfg.get("zp_scatter_reject", 1.0))
    if zp_scatter > zp_reject:
        logger.warning("Zero-point scatter %.2f mag exceeds %.2f — no measurement",
                       zp_scatter, zp_reject)
        return None, _rejection(
            "zero_point", "zero_point_unstable",
            f"comparison stars disagree by {zp_scatter:.2f} mag",
            fits_path, target_name, comparison_stars=comp_audit)

    target_mag = target_instr + zero_point

    # Uncertainty: quadrature sum of target Poisson noise + zero-point scatter
    sigma_poisson = 1.0857 * (target_flux_err / target_flux) if target_flux_err > 0 else 0.05
    uncertainty   = float(math.sqrt(sigma_poisson ** 2 + zp_scatter ** 2))

    # ── Step 7: Ancillary quantities ──────────────────────────────────────────
    snr     = float(target_flux / target_flux_err) if target_flux_err > 0 else 0.0
    airmass, airmass_prov = _compute_airmass_ex(header, config)
    bjd, time_prov = _compute_bjd_ex(header, ra_deg, dec_deg, config)

    # ── Step 8: Quality flag ──────────────────────────────────────────────────
    n_comp_used = int(len(zp_arr))
    quality_flag, quality_reasons = evaluate_quality(
        {
            "snr":              snr,
            "uncertainty":      uncertainty,
            "n_comparison_stars": n_comp_used,
            "airmass":          airmass,
            "zp_scatter":       zp_scatter,
            "target_saturated": target_saturated,
            "target_blended":   target_blended,
            "wcs_source":       wcs_source,
        },
        phot_cfg,
    )

    elapsed = time.monotonic() - t0
    logger.info(
        "Pipeline done in %.1f s — %s  mag=%.3f±%.3f  SNR=%.1f  "
        "comp=%d  airmass=%s  quality=%s",
        elapsed, target_name, target_mag, uncertainty,
        snr, n_comp_used,
        f"{airmass:.2f}" if airmass is not None else "unknown", quality_flag,
    )

    # ── Step 8b: Sky surface brightness ──────────────────────────────────────
    pixel_scale = float(phot_cfg.get("pixel_scale") or 2.4)
    if bkg_med > 0 and pixel_scale > 0:
        sky_mag = round(zero_point - 2.5 * math.log10(bkg_med) + 5.0 * math.log10(pixel_scale), 2)
    else:
        sky_mag = None

    # ── Step 9: Patrol check (opt-in) ────────────────────────────────────────
    patrol_alerts: list = []
    if phot_cfg.get("patrol_enabled", False):
        try:
            patrol_alerts = _run_patrol_check(
                data, wcs, bkg_med, bkg_std, fwhm_px,
                comp_in_field, zero_point, phot_cfg,
            )
            if patrol_alerts:
                logger.warning("Patrol: %d alert(s) in field of %s",
                               len(patrol_alerts), target_name)
        except Exception as _pe:
            logger.warning("Patrol check error: %s", _pe)

    # ── Step 10a: Full-frame survey extraction (opt-in) ───────────────────────
    # Every catalog-matched star in the field, measured with the same aperture
    # geometry and the frame's ensemble zero point. Only runs when that zero
    # point is trustworthy — a scattered ZP would poison every survey mag.
    survey_sources: list = []
    if phot_cfg.get("survey_enabled", False):
        max_zp_scatter = float(phot_cfg.get("survey_max_zp_scatter", 0.15))
        if zp_scatter <= max_zp_scatter:
            try:
                center_ra, center_dec = (float(v) for v in
                                         wcs.pixel_to_world_values(w / 2.0, h / 2.0))
                scale = _wcs_pixel_scale(wcs) or pixel_scale
                half_diag_deg = 0.5 * math.hypot(w, h) * scale / 3600.0
                survey_mag_limit = float(phot_cfg.get("survey_mag_limit", mag_limit + 2.0))
                cat_stars = _load_survey_catalog(
                    center_ra, center_dec, half_diag_deg, survey_mag_limit,
                    n_max=int(phot_cfg.get("survey_catalog_max", 600)))
                survey_sources, _, _ = _run_survey_extraction(
                    data, wcs, bkg_med, bkg_std, fwhm_px,
                    ap_r, ann_in, ann_out, read_noise, gain,
                    cat_stars, phot_cfg,
                    zero_point=zero_point, zp_scatter=zp_scatter,
                    bayer_smoothed=bayer_smoothed)
            except Exception as _se:
                logger.warning("Survey extraction error: %s", _se)
        else:
            logger.info("Survey extraction skipped: zp_scatter %.3f > %.3f",
                        zp_scatter, max_zp_scatter)

    _record_characterization(wcs, w, h, fwhm_px, survey_sources)

    # ── Step 10b: Provenance ──────────────────────────────────────────────────
    # Everything needed to audit this measurement after the fact: which stars
    # calibrated it, from which catalogs, why any were rejected, the exact
    # aperture geometry, and where the WCS and timestamp came from.  Extra keys
    # are ignored by Measurement.from_dict, so cloud ingestion is unaffected;
    # the node's AAVSO audit record (JSON) captures the full block.
    provenance = {
        "pipeline_version":  PIPELINE_VERSION,
        "wcs_source":        wcs_source if isinstance(wcs_source, str) else "unknown",
        "astap_message":     (_LAST_WCS_ENSURE.get("astap_message")
                              if wcs_source == "pointing" else None),
        "astap_timed_out":   bool(_LAST_WCS_ENSURE.get("astap_timed_out"))
                              if wcs_source == "pointing" else False,
        "time":              time_prov,
        "airmass":           airmass_prov,
        "aperture_px": {
            "radius":        round(ap_r, 2),
            "annulus_inner": round(ann_in, 2),
            "annulus_outer": round(ann_out, 2),
        },
        "fwhm_px":           round(fwhm_px, 2),
        "gain_e_per_adu":    round(gain, 3),
        "read_noise_e":      round(read_noise, 2),
        "saturation_adu":    sat_adu,
        "target_wcs_xy_px":  [round(float(raw_positions[0][0]), 2),
                               round(float(raw_positions[0][1]), 2)],
        "target_xy_px":      [round(tx, 2), round(ty, 2)],
        "target_centroid_shift_px": round(float(math.hypot(
            tx - raw_positions[0][0], ty - raw_positions[0][1])), 2),
        "target_peak_adu":   round(target_peak_adu, 1),
        "target_saturated":  target_saturated,
        "target_blended":    target_blended,
        "target_blend_neighbour": blend_details[0],
        "sky_median_adu":    round(float(bkg_med), 2),
        "sky_std_adu":       round(float(bkg_std), 2),
        "catalogs_queried":  [str(c) for c in catalogs],
        # Make catalog fallback visible from the stored measurement itself;
        # individual comparison-star entries retain their own source labels.
        "catalog_sources_used": sorted({
            str(star.get("source")) for star in comp_audit
            if star.get("used") and star.get("source")
        }),
        "comparison_stars":  comp_audit,
        "n_comp_candidates": len(comp_stars),
        "n_comp_in_field":   len(comp_in_field),
        "n_comp_used":       n_comp_used,
    }

    return {
        "target_name":      target_name,
        "bjd":              round(bjd, 6),
        "hjd":              time_prov.get("hjd_utc"),
        "ra_deg":           round(float(ra_deg), 6),
        "dec_deg":          round(float(dec_deg), 6),
        "magnitude":        round(target_mag, 4),
        "instrumental_magnitude": round(target_instr, 5),
        "uncertainty":      round(uncertainty, 4),
        "filter":           filter_name,
        "physical_filter": hdr_filter or None,
        "airmass":          round(airmass, 3) if airmass is not None else None,
        "fwhm":             round(fwhm_px, 2),
        "snr":              round(snr, 1),
        "comparison_stars": n_comp_used,
        "quality_flag":     quality_flag,
        "quality_reasons":  quality_reasons,
        "node_id":          node_id,
        "zero_point":       round(zero_point, 3),
        "zp_scatter":       round(zp_scatter, 3),
        "fits_file":        os.path.basename(fits_path),
        "sky_mag":          sky_mag,
        "patrol_alerts":    patrol_alerts,
        "survey_sources":   survey_sources,
        "date_obs":         str(header.get("DATE-OBS", "") or ""),
        "item_id":          str(header.get("BSITEM", "") or ""),
        "bundle_id":        str(header.get("BSBUNDLE", "") or ""),
        "provenance":       provenance,
    }, None


# ── Quality gates ──────────────────────────────────────────────────────────────

def evaluate_quality(metrics: dict, phot_cfg: dict) -> tuple:
    """
    Pure quality-gate evaluation for one measurement.

    metrics keys: snr, uncertainty, n_comparison_stars, airmass, zp_scatter,
    target_saturated, target_blended.

    Returns (flag, reasons):
        flag     – "good" | "acceptable" | "poor"
        reasons  – list of machine-readable dicts, one per gate that did not
                   pass at the "good" level:
                   {"check": ..., "value": ..., "threshold": ..., "outcome":
                    "fail" (forces poor) or "warn" (blocks good only)}
                   Empty list ⇔ flag == "good".

    Gate semantics (thresholds from phot_cfg, defaults in parentheses):
        target_saturated              → poor            (hard fail)
        target_blended                → poor            (hard fail)
        zp_scatter > zp_scatter_max   → poor            (0.30 mag)
        zp_scatter > zp_scatter_warn  → not good        (0.15 mag)
        snr < snr_threshold           → not good  (20); < half → poor
        uncertainty ≥ max_uncertainty → not good (0.3); ≥ 1.5× → poor
        n_comp < min_comparison_stars → not good   (3); < 2    → poor
        airmass ≥ max_airmass         → not good  (3.0)
    """
    snr        = float(metrics.get("snr", 0.0))
    unc        = float(metrics.get("uncertainty", 9.99))
    n_comp     = int(metrics.get("n_comparison_stars", 0))
    raw_airmass = metrics.get("airmass")
    airmass = float(raw_airmass) if raw_airmass is not None else None
    zp_scatter = float(metrics.get("zp_scatter", 0.0))
    saturated  = bool(metrics.get("target_saturated", False))
    blended    = bool(metrics.get("target_blended", False))

    min_comp      = int(phot_cfg.get("min_comparison_stars", 3))
    snr_threshold = float(phot_cfg.get("snr_threshold", 20))
    max_unc       = float(phot_cfg.get("max_uncertainty", 0.3))
    max_airmass   = float(phot_cfg.get("max_airmass", 3.0))
    zp_warn       = float(phot_cfg.get("zp_scatter_warn", 0.15))
    zp_max        = float(phot_cfg.get("zp_scatter_max", 0.30))

    reasons: list = []

    def _flag(check: str, value, threshold, outcome: str) -> None:
        reasons.append({
            "check": check,
            "value": round(value, 4) if isinstance(value, float) else value,
            "threshold": threshold,
            "outcome": outcome,
        })

    if saturated:
        _flag("target_saturated", True, False, "fail")
    if blended:
        _flag("target_blended", True, False, "fail")
    # Issue #136: when SNR already clears the poor-fail floor (half of
    # snr_threshold) and scatter is only modestly above zp_scatter_max, treat
    # as warn → quality=acceptable so AAVSO can submit without submit_poor_quality.
    # Still hard-fail when scatter is badly wrong (>1.5× max) or SNR is poor.
    if zp_scatter > zp_max:
        soft_ok = (
            snr >= snr_threshold * 0.5
            and zp_scatter <= zp_max * 1.5
            and not saturated
            and not blended
        )
        _flag("zp_scatter", zp_scatter, zp_max, "warn" if soft_ok else "fail")
    elif zp_scatter > zp_warn:
        _flag("zp_scatter", zp_scatter, zp_warn, "warn")

    if snr < snr_threshold * 0.5:
        _flag("snr", snr, snr_threshold * 0.5, "fail")
    elif snr < snr_threshold:
        _flag("snr", snr, snr_threshold, "warn")

    if unc >= max_unc * 1.5:
        _flag("uncertainty", unc, max_unc * 1.5, "fail")
    elif unc >= max_unc:
        _flag("uncertainty", unc, max_unc, "warn")

    if n_comp < 2:
        _flag("comparison_stars", n_comp, 2, "fail")
    elif n_comp < min_comp:
        _flag("comparison_stars", n_comp, min_comp, "warn")

    if airmass is None:
        _flag("airmass", None, max_airmass, "warn")
    elif airmass >= max_airmass:
        _flag("airmass", airmass, max_airmass, "warn")

    # Pointing / fallback WCS (ASTAP miss) is usable for VSP+comps but is not
    # plate-solved astrometry — never claim quality=good (issue #79).
    wcs_src = str(metrics.get("wcs_source") or "")
    if wcs_src == "pointing":
        _flag("wcs_source", wcs_src, "solved", "warn")

    if any(r["outcome"] == "fail" for r in reasons):
        return "poor", reasons
    if reasons:
        return "acceptable", reasons
    return "good", reasons


def classify_snr_failure(
    snr: float,
    exp_dur: Optional[float] = None,
    prior_snr: Optional[float] = None,
    prior_exp_dur: Optional[float] = None,
    collapse_snr_floor: float = 2.0,
) -> str:
    """Classify *why* a quality=poor frame failed on SNR, for issue #96.

    A quality=poor result can mean two very different things:

    - "collapse": the field is empty, the pointing is wrong, or the lock
      failed. Signature: SNR is near zero, or SNR got WORSE despite a
      *longer* exposure (more integration time should only ever help a real
      but faint star). The fix is to abort the pointing and recenter, not to
      linger on a dead field with an even longer exposure.
    - "borderline": a real but faint star. SNR is low but plausible, and
      either there is no prior attempt to compare against or SNR is moving
      the right direction. More integration time / more frames is fine here
      — it's still subject to the quality gate.

    ``exp_dur``/``prior_exp_dur`` are exposure durations in seconds for the
    current and previous attempt on the same target (``None`` when unknown).
    Never used to weaken ``evaluate_quality`` itself — this only decides the
    retry strategy for a result that has already been flagged poor.
    """
    if snr <= collapse_snr_floor:
        return "collapse"
    if (
        prior_snr is not None
        and prior_exp_dur is not None
        and exp_dur is not None
        and exp_dur > prior_exp_dur
        and snr <= prior_snr
    ):
        return "collapse"
    return "borderline"

# Reason codes that mean the frame is an empty / wrong field (issue #116),
# not a faint-but-real star. These must take the same recenter+retry path as
# SNR collapse (issue #96 / PR #114) rather than leaving last_submission null
# with no retry.
_LAST_WCS_ENSURE: dict = {}

def _pointing_wcs_untrusted(snaps: list, fwhm_px: float) -> Optional[dict]:
    """Why a pointing-only WCS should not be measured with, or None (#269).

    ``snaps`` holds, for the target then each comparison star, the (dx, dy)
    the centroid moved to reach a real source, or None where no source was
    found. The pointing WCS assumes an orientation the mount never measured
    (an alt-az Seestar's field rotates through the night), so it is used only
    when the stars confirm it: the target and at least two comparison stars
    found, all moved by about the same amount. A wrong rotation or scale
    sends each star a different way, and those frames are rejected instead
    of measuring empty sky (Starfront 2026-12-10, SS Cyg: comps ~110 px from
    where the chart puts them).
    """
    if not snaps:
        return {"why": "no positions to check", "target_found": False,
                "comps_found": 0}
    target, comps = snaps[0], snaps[1:]
    found = [c for c in comps if c is not None]
    out = {"target_found": target is not None, "comps_found": len(found)}
    if len(found) < 2:
        out["why"] = (f"only {len(found)} of {len(comps)} comparison stars "
                      f"sit at their expected positions")
        return out
    if target is None and len(found) < 3:
        # A faint variable may not stand out on its own, but then the
        # comparison stars alone must make the case for the orientation.
        out["why"] = (f"no star sits at the target's expected position and "
                      f"only {len(found)} comparison stars confirm the field")
        return out
    moves = ([target] if target is not None else []) + found
    mdx = float(np.median([m[0] for m in moves]))
    mdy = float(np.median([m[1] for m in moves]))
    spread = max(math.hypot(m[0] - mdx, m[1] - mdy) for m in moves)
    tol = max(4.0, 2.0 * float(fwhm_px or 0.0))
    out["spread_px"] = round(spread, 1)
    if spread > tol:
        out["why"] = (f"the stars found near the expected positions are "
                      f"offset in different directions (spread {spread:.0f} px "
                      f"> {tol:.0f} px), so the assumed field orientation is "
                      f"wrong")
        return out
    return None


EMPTY_FIELD_REASON_CODES = frozenset({
    "too_few_comparison_stars",
    "no_comparison_stars",
    "target_off_frame",
    "pointing_model_off",
    "comparison_stars_undetected",
})


def is_empty_field_rejection(rejection: Optional[dict]) -> bool:
    """True when *rejection* means no usable stars in the field (issue #116).

    Empty-field rejects happen *before* SNR/quality scoring, so they never
    reach ``classify_snr_failure`` / ``_handle_poor_quality_result``. Callers
    must route them onto the same recenter+retry path themselves.
    """
    if not isinstance(rejection, dict):
        return False
    code = str(rejection.get("reason_code") or "").strip()
    return code in EMPTY_FIELD_REASON_CODES




# ── WCS celestial helpers (Starfront 2026-09-20/21 wcs_transform_failed) ─────
#
# Seestar (and some partial ASTAP writes) can leave CRVAL1/CRVAL2 + CD1_1 in the
# header without celestial CTYPE cards.  astropy then builds a *non-celestial*
# WCS: world_to_pixel(SkyCoord) raises
#   "Number of world inputs (1) does not match expected (2)"
# and pixel_to_world returns a list of Quantities (so ".ra" →
#   "'list' object has no attribute 'ra'").
# Treat only celestial TAN/SIN/… axes as usable for photometry.


def _ctype_is_celestial(value) -> bool:
    """True when a CTYPE card names a celestial RA/Dec projection."""
    if value is None:
        return False
    s = str(value).strip().upper()
    if not s:
        return False
    # Standard forms: RA---TAN, DEC--TAN, RA---SIN, GLON-TAN, …
    return (
        s.startswith("RA")
        or s.startswith("DEC")
        or s.startswith("GLON")
        or s.startswith("GLAT")
    )


def _header_has_celestial_wcs(hdr) -> bool:
    """Header has a 2-D celestial WCS photometry can feed SkyCoord into."""
    try:
        if "CRVAL1" not in hdr or "CRVAL2" not in hdr:
            return False
        if "CD1_1" not in hdr and "CDELT1" not in hdr:
            return False
        if not (
            _ctype_is_celestial(hdr.get("CTYPE1"))
            and _ctype_is_celestial(hdr.get("CTYPE2"))
        ):
            return False
        return True
    except Exception:
        return False


def _wcs_from_header(header) -> Optional[WCS]:
    """Load a 2-D celestial WCS, or None if missing / non-celestial / broken."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            wcs = WCS(header, naxis=2)
        if not getattr(wcs, "has_celestial", False):
            return None
        return wcs
    except Exception as exc:
        logger.debug("WCS load failed: %s", exc)
        return None


def _fits_celestial_wcs_ok(fits_path: str) -> bool:
    """True when ``fits_path`` currently carries a loadable celestial WCS."""
    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            if not _header_has_celestial_wcs(hdr):
                return False
            return _wcs_from_header(hdr) is not None
    except Exception:
        return False


def _world_to_pixel_sky(wcs: WCS, sky: SkyCoord):
    """Pixel (x, y) for a SkyCoord; celestial path with numeric fallback.

    Prefer the high-level SkyCoord path.  If a non-celestial WCS somehow slips
    through, fall back to world_to_pixel_values(ra, dec) so we do not raise the
    Starfront ``Number of world inputs (1) does not match expected (2)`` error.
    """
    try:
        tx, ty = wcs.world_to_pixel(sky)
        return float(tx), float(ty)
    except Exception as primary:
        try:
            tx, ty = wcs.world_to_pixel_values(
                float(sky.ra.deg), float(sky.dec.deg)
            )
            return float(tx), float(ty)
        except Exception:
            raise primary


def _pixel_to_skycoord(wcs: WCS, px: float, py: float) -> Optional[SkyCoord]:
    """SkyCoord for a pixel; harden against list/Quantity returns from bad WCS."""
    try:
        sky = wcs.pixel_to_world(px, py)
        if isinstance(sky, SkyCoord):
            return sky
        # Non-celestial WCS returns a list of Quantities — rebuild a SkyCoord.
        if isinstance(sky, (list, tuple)) and len(sky) >= 2:
            ra = sky[0]
            dec = sky[1]
            ra_deg = (
                float(ra.to_value(u.deg)) if hasattr(ra, "to_value") else float(ra)
            )
            dec_deg = (
                float(dec.to_value(u.deg)) if hasattr(dec, "to_value") else float(dec)
            )
            return SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
    except Exception:
        pass
    try:
        ra_deg, dec_deg = (float(v) for v in wcs.pixel_to_world_values(px, py))
        return SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
    except Exception as exc:
        logger.debug("pixel_to_skycoord failed: %s", exc)
        return None


# ── Step 1 helpers: WCS / plate solving ───────────────────────────────────────

def _mark_solved_wcs_source(fits_path: str, source: str) -> None:
    """Persist that this WCS came from an independent plate solve."""
    try:
        with fits.open(fits_path, mode="update", memmap=False,
                       ignore_missing_simple=True) as hdul:
            hdul[0].header["BS_WCS"] = (source, "Independent plate-solve provenance")
            hdul.flush()
    except Exception as exc:
        logger.warning("Could not persist solved WCS provenance in %s: %s",
                       os.path.basename(fits_path), exc)


_STANDING_TARGET_MAX_SEP_DEG = 10.0


def _standing_target_separation(tgt_cfg: dict, header_ra, header_dec) -> Optional[float]:
    """Degrees between a config target and a frame's RA/DEC headers, or None."""
    try:
        ra1, dec1 = math.radians(float(tgt_cfg["ra_deg"])), math.radians(float(tgt_cfg["dec_deg"]))
        ra2, dec2 = math.radians(float(header_ra)), math.radians(float(header_dec))
    except (KeyError, TypeError, ValueError):
        return None
    c = (math.sin(dec1) * math.sin(dec2)
         + math.cos(dec1) * math.cos(dec2) * math.cos(ra1 - ra2))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def _ensure_wcs(fits_path: str, ra_deg: float, dec_deg: float,
                *,
                solver: str = "astap",
                astap_path: str = "astap",
                solve_field_path: str = "solve-field",
                search_radius: float = 10.0,
                pixel_scale: Optional[float] = None,
                force: bool = False,
                pointing: Optional[tuple] = None) -> Optional[str]:
    """
    Ensure the FITS file has a valid WCS, plate-solving if needed.

    Returns a truthy string naming the WCS source ("header", "solved_astrometry",
    "solved_astap", "pointing") so provenance can record where the astrometry
    came from, or None when no WCS could be obtained.

    solver  – "astrometry" (Astrometry.net's solve-field) or "astap".
    force   – when True, re-solve even if a WCS is already present. The Seestar
              writes an onboard WCS whose alt-az astrometry can be off by tens of
              arcsec; forcing a fresh solve on each stack removes that error
              before comparison stars are cross-matched to pixels.
    """
    global _LAST_WCS_ENSURE
    _LAST_WCS_ENSURE = {"solver": solver, "force": bool(force)}

    # Reuse an existing *celestial* WCS unless the caller insists on a fresh solve.
    # CRVAL+CD alone is not enough: Seestar can write those without CTYPE RA/Dec,
    # and astropy then rejects SkyCoord world_to_pixel (Starfront 2026-09-20/21).
    if not force:
        try:
            with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
                hdr = hdul[0].header
                if hdr.get("BS_WCS") == "pointing":
                    logger.info(
                        "Existing WCS is pointing-based — re-injecting with "
                        "telescope RA/DEC from header"
                    )
                    # fall through so _inject_pointing_wcs corrects CRVAL
                elif _header_has_celestial_wcs(hdr) and _wcs_from_header(hdr) is not None:
                    logger.info("Celestial WCS already in FITS header — skipping plate solve")
                    provenance = str(hdr.get("BS_WCS") or "")
                    if provenance in {"solved_astrometry", "solved_astap"}:
                        return provenance
                    return "header"
                elif "CRVAL1" in hdr and "CRVAL2" in hdr and (
                    "CD1_1" in hdr or "CDELT1" in hdr
                ):
                    logger.warning(
                        "FITS has CRVAL/CD(ELT) but non-celestial CTYPE "
                        "(CTYPE1=%r CTYPE2=%r) — ignoring and re-solving / "
                        "pointing-fallback (wcs_transform_failed guard)",
                        hdr.get("CTYPE1"), hdr.get("CTYPE2"),
                    )
        except Exception as exc:
            logger.warning("Could not inspect FITS header: %s", exc)
    else:
        logger.info("force_plate_solve enabled — re-solving stack with %s", solver)

    astap_msg = None
    astap_fov = _image_height_fov_deg(fits_path, pixel_scale)
    if solver == "astrometry":
        if _run_astrometry_net(fits_path, ra_deg, dec_deg,
                               solve_field_path, search_radius, pixel_scale):
            if _fits_celestial_wcs_ok(fits_path):
                _LAST_WCS_ENSURE["source"] = "solved_astrometry"
                _mark_solved_wcs_source(fits_path, "solved_astrometry")
                return "solved_astrometry"
            logger.warning(
                "Astrometry.net reported success but WCS is non-celestial — "
                "falling back"
            )
        logger.warning("Astrometry.net solve failed — falling back to ASTAP")
        astap_res = _run_astap(fits_path, ra_deg, dec_deg, astap_path, search_radius,
                                fov_deg=astap_fov)
        if astap_res and _fits_celestial_wcs_ok(fits_path):
            _LAST_WCS_ENSURE["source"] = "solved_astap"
            _mark_solved_wcs_source(fits_path, "solved_astap")
            return "solved_astap"
        if astap_res:
            logger.warning(
                "ASTAP reported success but WCS is non-celestial — "
                "falling back to pointing WCS"
            )
        astap_msg = getattr(astap_res, "message", None) or "ASTAP failed"
    else:
        logger.info("Running ASTAP plate solver")
        astap_res = _run_astap(fits_path, ra_deg, dec_deg, astap_path, search_radius,
                                fov_deg=astap_fov)
        if astap_res and _fits_celestial_wcs_ok(fits_path):
            _LAST_WCS_ENSURE["source"] = "solved_astap"
            _mark_solved_wcs_source(fits_path, "solved_astap")
            return "solved_astap"
        if astap_res:
            logger.warning(
                "ASTAP reported success but WCS is non-celestial — "
                "falling back to pointing WCS"
            )
        astap_msg = getattr(astap_res, "message", None) or "ASTAP failed"

    if astap_msg:
        _LAST_WCS_ENSURE["astap_message"] = str(astap_msg)[:600]
        # Surface timeouts distinctly so MCP/status is not just empty has_wcs
        # (issue #134 — Starfront T CrB ASTAP 90s timeout).
        if "timed out" in str(astap_msg).lower():
            _LAST_WCS_ENSURE["astap_timed_out"] = True

    # Plate solve unavailable / timed out — fall back to a simple TAN WCS from
    # telescope pointing + pixel scale (issue #134). Prefer configured scale;
    # default to Seestar S50 2.4"/px so AUID/target photometry can still place
    # VSP comps (quality will warn via wcs_source=pointing).
    # The frame's own RA/DEC is where the telescope pointed; ra_deg/dec_deg
    # are the target's, only a solve hint.
    if pointing and pointing[0] is not None and pointing[1] is not None:
        ra_deg, dec_deg = float(pointing[0]), float(pointing[1])
    try:
        scale = float(pixel_scale) if pixel_scale not in (None, "") else 2.4
    except (TypeError, ValueError):
        scale = 2.4
    if scale <= 0:
        scale = 2.4

    logger.warning(
        "Plate solve unavailable (%s) — constructing approximate WCS from "
        "telescope pointing (RA=%.4f° Dec=%.4f°, scale=%.3f\"/px).  "
        "Quality will warn; install/fix ASTAP for accurate astrometry "
        "(issue #134).",
        astap_msg or "no solution",
        ra_deg, dec_deg, scale,
    )
    if _inject_pointing_wcs(fits_path, ra_deg, dec_deg, scale):
        _LAST_WCS_ENSURE["source"] = "pointing"
        _LAST_WCS_ENSURE["pixel_scale"] = scale
        _LAST_WCS_ENSURE["fallback"] = True
        return "pointing"

    logger.error(
        "Plate solve failed and pointing-WCS injection failed — "
        "cannot proceed without WCS (astap=%s).",
        astap_msg or "unknown",
    )
    _LAST_WCS_ENSURE["source"] = None
    return None


def _inject_pointing_wcs(fits_path: str, ra_deg: float, dec_deg: float,
                         pixel_scale_arcsec: float) -> bool:
    """Write a simple TAN WCS into the FITS header from telescope pointing.

    Prefers RA/DEC keywords already in the FITS header (telescope mount's
    reported pointing) over the caller-supplied target coords, because the
    mount pointing is what physically centres the frame.  Falls back to
    ra_deg/dec_deg if those keys are absent.

    Strips any prior WCS cards first so leftover non-celestial CRVAL+CD
    (empty CTYPE) cannot mix with the new TAN solution and reopen the
    Starfront ``wcs_transform_failed`` / ``list has no attribute ra`` path.
    """
    try:
        with fits.open(fits_path, mode="update", memmap=False,
                       ignore_missing_simple=True) as hdul:
            hdr  = hdul[0].header
            # Use the mount's reported pointing if present; else target coords
            tel_ra  = float(hdr.get("RA",  ra_deg))
            tel_dec = float(hdr.get("DEC", dec_deg))
            h, w = hdul[0].data.shape[-2], hdul[0].data.shape[-1]
            ps   = pixel_scale_arcsec / 3600.0  # arcsec → degrees
            _strip_wcs(hdr)
            hdr["CTYPE1"] = ("RA---TAN", "TAN projection")
            hdr["CTYPE2"] = ("DEC--TAN", "TAN projection")
            hdr["CUNIT1"] = ("deg", "WCS unit")
            hdr["CUNIT2"] = ("deg", "WCS unit")
            hdr["CRPIX1"] = (w / 2.0 + 0.5, "Reference pixel X")
            hdr["CRPIX2"] = (h / 2.0 + 0.5, "Reference pixel Y")
            hdr["CRVAL1"] = (tel_ra,  "Reference RA (deg)")
            hdr["CRVAL2"] = (tel_dec, "Reference Dec (deg)")
            hdr["CDELT1"] = (-ps,  "deg/pixel (RA, East-left)")
            hdr["CDELT2"] = ( ps,  "deg/pixel (Dec)")
            hdr["RADESYS"] = ("ICRS", "Reference frame")
            hdr["BS_WCS"]  = ("pointing", "WCS source: telescope pointing")
            hdul.flush()
        # Confirm SkyCoord transforms will work before claiming success.
        if not _fits_celestial_wcs_ok(fits_path):
            logger.error(
                "Pointing WCS inject wrote header but WCS is still non-celestial"
            )
            return False
        return True
    except Exception as exc:
        logger.error("Could not inject pointing WCS: %s", exc)
        return False


def _image_height_fov_deg(fits_path: str, pixel_scale) -> Optional[float]:
    """Image-height field of view in degrees (ASTAP ``-fov``), or None.

    Needs the plate scale (arcsec/px) and the image height from the FITS
    header; returns None if either is unavailable so ASTAP keeps its default.
    """
    try:
        scale = float(pixel_scale)
        if scale <= 0:
            return None
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            height = int(hdul[0].header.get("NAXIS2") or 0)
        if height <= 0:
            return None
        return height * scale / 3600.0
    except (TypeError, ValueError, OSError):
        return None


def _run_astrometry_net(fits_path: str, ra_deg: float, dec_deg: float,
                        solve_field_path: str = "solve-field",
                        search_radius: float = 10.0,
                        pixel_scale: Optional[float] = None) -> bool:
    """
    Plate-solve with Astrometry.net's ``solve-field`` and write the resulting WCS
    (including SIP distortion terms) back into ``fits_path`` in place.

    ``solve-field`` writes its products to a scratch directory; we read the
    ``<base>.wcs`` header it produces and merge those keywords into the original
    file, so downstream ``WCS(header)`` construction is unchanged.
    """
    import shutil

    base    = os.path.splitext(os.path.basename(fits_path))[0]
    # Use the system temp directory for solve-field scratch output.
    workdir = tempfile.mkdtemp(prefix="bs_anet_")
    # Also copy the input FITS into /tmp so solve-field's path handling is consistent.
    solve_input = os.path.join(workdir, base + ".fits")
    shutil.copy2(fits_path, solve_input)
    cmd = [
        solve_field_path, solve_input,
        "--overwrite", "--no-plots", "--no-verify",
        "--ra",  f"{ra_deg:.6f}",
        "--dec", f"{dec_deg:.6f}",
        "--radius", f"{float(search_radius):.3f}",
        "--dir", workdir,
        # We only want the .wcs header back; suppress the other heavy products.
        "--new-fits", "none",
        "--corr", "none", "--rdls", "none", "--match", "none",
        "--solved", "none", "--index-xyls", "none",
        "--cpulimit", "120",
    ]
    if pixel_scale:
        ps = float(pixel_scale)
        cmd += [
            "--scale-units", "arcsecperpix",
            "--scale-low",  f"{ps * 0.8:.4f}",
            "--scale-high", f"{ps * 1.2:.4f}",
        ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        wcs_path = os.path.join(workdir, base + ".wcs")
        if result.returncode == 0 and os.path.exists(wcs_path):
            if _inject_wcs(fits_path, wcs_path):
                logger.info("Astrometry.net plate solve succeeded")
                return True
            logger.error("Astrometry.net solved but WCS could not be written back")
            return False
        logger.error("Astrometry.net failed (rc=%d): %s",
                     result.returncode, (result.stderr or result.stdout)[:300])
        return False
    except FileNotFoundError:
        logger.error(
            "solve-field not found at '%s'. Install Astrometry.net "
            "(https://astrometry.net) with index files for your field scale and "
            "set photometry.solve_field_path in config.yaml",
            solve_field_path,
        )
        return False
    except subprocess.TimeoutExpired:
        logger.error("Astrometry.net timed out after 180 s")
        return False
    except Exception as exc:
        logger.error("Astrometry.net error: %s", exc)
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# WCS keyword roots written by plate solvers (and any stale Seestar WCS we want
# to clear before injecting a fresh solution). SIP distortion uses A_/B_/AP_/BP_.
_WCS_SCALAR_KEYS = (
    "WCSAXES", "EQUINOX", "EPOCH", "LONPOLE", "LATPOLE",
    "RADESYS", "RADECSYS", "A_ORDER", "B_ORDER", "AP_ORDER", "BP_ORDER",
)
_WCS_PREFIXES = (
    "CRVAL", "CRPIX", "CDELT", "CTYPE", "CUNIT", "CROTA",
    "CD1_", "CD2_", "PC1_", "PC2_", "A_", "B_", "AP_", "BP_",
)
# Structural / bookkeeping cards in a .wcs file that must NOT be copied across.
_WCS_SKIP_KEYS = {
    "SIMPLE", "BITPIX", "NAXIS", "NAXIS1", "NAXIS2", "EXTEND", "END",
    "COMMENT", "HISTORY", "DATE", "IMAGEW", "IMAGEH", "BSCALE", "BZERO",
}


def _is_wcs_key(key: str) -> bool:
    return key in _WCS_SCALAR_KEYS or any(key.startswith(p) for p in _WCS_PREFIXES)


def _strip_wcs(header) -> None:
    """Remove existing WCS keywords from a FITS header (in place)."""
    for key in [k for k in list(header.keys()) if k and _is_wcs_key(k)]:
        try:
            del header[key]
        except (KeyError, ValueError):
            pass


def _inject_wcs(fits_path: str, wcs_path: str) -> bool:
    """
    Copy WCS keywords from a solve-field ``.wcs`` header into ``fits_path``,
    replacing any pre-existing WCS so old and new solutions can't mix.
    """
    try:
        wcs_hdr = fits.Header.fromfile(
            wcs_path, sep="", endcard=True, padding=True,
        )
    except Exception:
        # .wcs is a normal (header-only) FITS file; fall back to a full open.
        try:
            with fits.open(wcs_path) as whdul:
                wcs_hdr = whdul[0].header
        except Exception as exc:
            logger.error("Cannot read solved WCS header %s: %s", wcs_path, exc)
            return False

    try:
        with fits.open(fits_path, mode="update", memmap=False,
                       ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            _strip_wcs(hdr)
            for card in wcs_hdr.cards:
                key = card.keyword
                if not key or key in _WCS_SKIP_KEYS:
                    continue
                if _is_wcs_key(key):
                    hdr[key] = (card.value, card.comment)
            hdul.flush()
        return True
    except Exception as exc:
        logger.error("Cannot write WCS into %s: %s", fits_path, exc)
        return False


class AstapResult:
    """Outcome of an ASTAP invocation.

    Behaves as a plain bool in the existing ``if _run_astap(...):`` call
    sites (photometry pipeline), while also carrying the human-readable
    failure reason (e.g. ASTAP's own "No solution found!") so callers that
    need it — the auto-centering status/error field, see issue #79 — can
    surface it instead of a generic "solve failed" message.
    """
    __slots__ = ("ok", "message")

    def __init__(self, ok: bool, message: Optional[str] = None):
        self.ok = ok
        self.message = message

    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:
        return f"AstapResult(ok={self.ok!r}, message={self.message!r})"


# ── ASTAP arbitration (Starfront 2026-09-26) ─────────────────────────────────
# NodeAgent runs ASTAP from two kinds of callers: the photometry worker
# (background, one queued FITS after another) and auto-centering / live-stack
# recentering (interactive, an operator or the imaging handoff is waiting).
# With a deep photometry backlog the two ran ASTAP concurrently and centering
# iterations timed out (Error 1279 during live stacking). Only one ASTAP
# process runs at a time now, and interactive solves always go ahead of any
# waiting background solve. Arbitration never fails a solve: if a slot cannot
# be had within the wait budget the solve proceeds anyway (old behaviour).
ASTAP_INTERACTIVE = "interactive"
ASTAP_BACKGROUND = "background"
_ASTAP_INTERACTIVE_WAIT_S = 120.0   # > one 90 s ASTAP run already in flight
_ASTAP_BACKGROUND_WAIT_S = 600.0
_astap_tls = threading.local()


class _AstapArbiter:
    """Single ASTAP slot; interactive callers jump queued background callers."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self._busy_priority: Optional[str] = None
        self._interactive_waiting = 0

    def _blocked(self, background: bool) -> bool:
        return self._busy or (background and self._interactive_waiting > 0)

    @contextmanager
    def slot(self, priority: str = ASTAP_INTERACTIVE,
             wait_s: Optional[float] = None):
        background = priority == ASTAP_BACKGROUND
        if wait_s is None:
            wait_s = _ASTAP_BACKGROUND_WAIT_S if background else _ASTAP_INTERACTIVE_WAIT_S
        acquired = False
        with self._cond:
            if not background:
                self._interactive_waiting += 1
            try:
                deadline = time.monotonic() + max(0.0, float(wait_s))
                while self._blocked(background):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                if not self._busy:
                    self._busy = True
                    self._busy_priority = priority
                    acquired = True
            finally:
                if not background:
                    self._interactive_waiting -= 1
                    # A background waiter may now be unblocked.
                    self._cond.notify_all()
        if not acquired:
            logger.warning(
                "ASTAP slot still busy after %.0fs (%s solve) — running "
                "concurrently rather than failing", wait_s, priority,
            )
        try:
            yield acquired
        finally:
            if acquired:
                with self._cond:
                    self._busy = False
                    self._busy_priority = None
                    self._cond.notify_all()

    def status(self) -> dict:
        with self._cond:
            return {
                "busy": self._busy,
                "busy_priority": self._busy_priority,
                "interactive_waiting": self._interactive_waiting,
            }


_astap_arbiter = _AstapArbiter()


@contextmanager
def astap_priority(priority: str):
    """Mark ASTAP solves made by this thread as *priority* for the block.

    The photometry worker wraps each job in ``astap_priority("background")``;
    auto-centering's ``solve_image_array`` uses ``"interactive"`` explicitly,
    so a recenter launched from inside the photometry worker (SNR collapse)
    still jumps the queue. Unmarked callers default to interactive.
    """
    prev = getattr(_astap_tls, "priority", None)
    _astap_tls.priority = priority
    try:
        yield
    finally:
        _astap_tls.priority = prev


def astap_status() -> dict:
    """Snapshot of the ASTAP slot for status / MCP surfaces."""
    return _astap_arbiter.status()


def _run_astap(fits_path: str, ra_deg: float, dec_deg: float,
               astap_path: str, search_radius: float,
               fov_deg: Optional[float] = None) -> AstapResult:
    """Call ASTAP CLI to plate-solve and write WCS back into the FITS file.

    Returns an ``AstapResult`` — truthy on success, falsy on failure — whose
    ``.message`` carries the reason for a failure (missing binary, timeout,
    or ASTAP's own stderr/stdout such as "No solution found!").

    Runs through the process-wide ASTAP slot (see ``_AstapArbiter``) so a
    photometry backlog cannot contend with auto-centering.
    """
    priority = getattr(_astap_tls, "priority", None) or ASTAP_INTERACTIVE
    with _astap_arbiter.slot(priority):
        return _run_astap_unlocked(fits_path, ra_deg, dec_deg,
                                   astap_path, search_radius,
                                   fov_deg=fov_deg)


def _count_stars(fits_path: str) -> Optional[int]:
    """Stars detectable in the frame, to tell a blank sky from a solver fault."""
    try:
        from astropy.stats import sigma_clipped_stats
        from photutils.detection import DAOStarFinder

        data = np.asarray(fits.getdata(fits_path, ignore_missing_simple=True), dtype=float)
        while data.ndim > 2:
            data = data[0]
        _, median, std = sigma_clipped_stats(data, sigma=3.0)
        if not std > 0:
            return 0
        found = DAOStarFinder(fwhm=4.0, threshold=5.0 * std)(data - median)
        return 0 if found is None else len(found)
    except Exception as exc:
        logger.debug("Star count for solve diagnostics failed: %s", exc)
        return None


def _replace_hot_pixels(data: np.ndarray) -> np.ndarray:
    """Raw mosaic with isolated hot/dead-pixel spikes replaced, for solving.

    A hot pixel is one spike; a star covers several same-colour pixels. On the
    raw mosaic the sim solver (and real ASTAP's star detection) rejects such
    spikes, but bayer_luminance() spreads each spike over its 2x2 window, where
    it looks like a star. Those fake stars filled the solver's brightest-star
    list and every luminance solve failed (CI: simulated centering tests).
    A pixel is replaced by the median of its four same-colour neighbours (2 px
    away) only when it stands more than 8 sigma above all four of them and its
    brightest direct neighbour (one pixel away) is below a fifth of the spike's
    height above the local level. Even a one-pixel-wide star raises the pixels
    beside its peak well above that, so compact stars keep their peaks.
    """
    a = np.asarray(data, dtype=np.float32)
    if a.ndim != 2 or min(a.shape) < 5:
        return a
    pad = np.pad(a, 2, mode="edge")
    h, w = a.shape
    nb = np.stack([pad[0:h, 2:2 + w], pad[4:4 + h, 2:2 + w],
                   pad[2:2 + h, 0:w], pad[2:2 + h, 4:4 + w]])
    med_nb = np.median(nb, axis=0)
    adjacent = np.stack([pad[1:1 + h, 2:2 + w], pad[3:3 + h, 2:2 + w],
                         pad[2:2 + h, 1:1 + w], pad[2:2 + h, 3:3 + w]])
    sigma = float(np.median(np.abs(a - np.median(a)))) * 1.4826
    margin = 8.0 * max(sigma, 1.0)
    level = med_nb  # same-colour neighbours 2 px away: local level, not the star
    spike = a - level
    bad = (((a - nb.max(axis=0)) > margin)
           & ((adjacent.max(axis=0) - level) < 0.2 * spike))
    out = a.copy()
    out[bad] = med_nb[bad]
    return out


def _bayer_luminance_copy(fits_path: str) -> Optional[str]:
    """Write a luminance copy of a Bayer-mosaic frame for ASTAP, or None.

    NodeAgent saves Seestar frames as the raw colour mosaic (BAYERPAT). ASTAP
    detects stars on that checkerboard as if it were a mono image, so frames
    with hundreds of real stars came back "No solution found!" (Starfront
    2026-12-10/11, issues #262/#269). Photometry already measures
    bayer_luminance() of the mosaic, so solving that same image also keeps the
    WCS in the pixel frame the apertures are placed in.
    """
    tmp_path = None
    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            if not hdr.get("BAYERPAT"):
                return None
            data = hdul[0].data
            if data is None or np.ndim(data) != 2:
                return None
            from src.telescope_specs import bayer_luminance
            lum = bayer_luminance(_replace_hot_pixels(data), hdr.get("SATURATE"))
            out_hdr = hdr.copy()
        for key in ("BAYERPAT", "XBAYROFF", "YBAYROFF", "BSCALE", "BZERO"):
            out_hdr.remove(key, ignore_missing=True, remove_all=True)
        _strip_wcs(out_hdr)
        # System temp dir, never beside the frame: the image watcher would
        # ingest a scratch .fits in fits_export/ as a new exposure.
        fd, tmp_path = tempfile.mkstemp(suffix=".fits", prefix="bs_lum_")
        os.close(fd)
        fits.PrimaryHDU(data=np.asarray(lum, dtype=np.float32),
                        header=out_hdr).writeto(tmp_path, overwrite=True)
        return tmp_path
    except Exception as exc:
        _remove_solve_files(tmp_path)
        logger.warning("Could not build a luminance copy for the plate solve "
                       "(%s); solving the raw mosaic", exc)
        return None


def _remove_solve_files(path: Optional[str]) -> None:
    """Delete a temporary solve input and the .ini/.wcs files ASTAP leaves."""
    if not path:
        return
    stem = os.path.splitext(path)[0]
    for p in (path, stem + ".ini", stem + ".wcs"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def _run_astap_unlocked(fits_path: str, ra_deg: float, dec_deg: float,
                        astap_path: str, search_radius: float,
                        fov_deg: Optional[float] = None) -> AstapResult:
    """ASTAP solve; a Bayer mosaic is solved from its luminance (#262)."""
    lum_path = _bayer_luminance_copy(fits_path)
    if lum_path is None:
        return _run_astap_on(fits_path, ra_deg, dec_deg, astap_path,
                             search_radius, fov_deg)
    try:
        logger.info("ASTAP: solving the luminance of Bayer mosaic %s",
                    os.path.basename(fits_path))
        result = _run_astap_on(lum_path, ra_deg, dec_deg, astap_path,
                               search_radius, fov_deg)
        if not result:
            return AstapResult(False, f"{result.message} (solved the luminance "
                                      "of the Bayer mosaic)")
        if not _fits_celestial_wcs_ok(lum_path):
            return AstapResult(False, "ASTAP reported success but wrote no "
                                      "celestial WCS to the luminance copy")
        if not _inject_wcs(fits_path, lum_path):
            return AstapResult(False, "ASTAP solved the luminance copy but its "
                                      "WCS could not be written to the frame")
        try:
            with fits.open(fits_path, mode="update", memmap=False,
                           ignore_missing_simple=True) as hdul:
                hdr = hdul[0].header
                hdr["PLTSOLVD"] = (True, "ASTAP (Bayer luminance)")
                # A solved WCS replaces any earlier pointing fallback.
                hdr.remove("BS_WCS", ignore_missing=True, remove_all=True)
                hdul.flush()
        except Exception as exc:
            logger.debug("Could not mark PLTSOLVD: %s", exc)
        return result
    finally:
        _remove_solve_files(lum_path)


def _run_astap_on(fits_path: str, ra_deg: float, dec_deg: float,
                  astap_path: str, search_radius: float,
                  fov_deg: Optional[float] = None) -> AstapResult:
    """ASTAP solve with one retry and a diagnosable failure message."""
    if fov_deg is not None and not 0.05 <= float(fov_deg) <= 30.0:
        fov_deg = None
    db_dir, families = find_databases()
    warning = coverage_warning(families, fov_deg)
    if warning:
        logger.warning("ASTAP: %s", warning)

    def attempt(radius: float, fov: Optional[float]):
        return _invoke_astap(fits_path, ra_deg, dec_deg, astap_path, radius, fov, db_dir)

    tried = [(float(search_radius), fov_deg)]
    result, no_solution = attempt(*tried[0])
    # One retry, only when ASTAP ran and found nothing. A wrong plate scale is
    # the likely cause if we gave one (let ASTAP search for it); otherwise the
    # pointing hint is. Timeouts are not retried: either change is only slower.
    if no_solution:
        if fov_deg is not None:
            tried.append((float(search_radius), 0.0))
        elif float(search_radius) < 30.0:
            tried.append((min(float(search_radius) * 3.0, 30.0), None))
        if len(tried) > 1:
            logger.warning("ASTAP found no solution — retrying with -r %g -fov %s",
                           tried[1][0], "auto" if tried[1][1] == 0.0 else "default")
            result, no_solution = attempt(*tried[1])
    if result.ok:
        return result

    stars = _count_stars(fits_path)
    elongation = _median_star_elongation(fits_path) if stars else None
    # Issue #262: a mount several degrees off (wrong clock or site, #261)
    # puts the true field outside a 10-30 degree hint, and the frame fails
    # however many stars it has. When ASTAP ran, found nothing, and the frame
    # has plenty of round stars, search the whole sky once before giving up.
    blind_tried = False
    if (no_solution and stars is not None and stars >= _BLIND_SOLVE_MIN_STARS
            and (elongation is None or elongation < _TRAILED_ELONGATION)
            and max(r for r, _f in tried) < _BLIND_SOLVE_RADIUS):
        blind_tried = True
        tried.append((_BLIND_SOLVE_RADIUS, fov_deg))
        logger.warning("ASTAP found no solution near the pointing hint with %d "
                       "stars — trying a blind solve (-r %g)",
                       stars, _BLIND_SOLVE_RADIUS)
        result, _ = attempt(*tried[-1])
        if result.ok:
            off = _solved_offset_from_hint(fits_path, ra_deg, dec_deg)
            note = ("solved without the pointing hint"
                    + (f": the field is {off:.1f}° from where the mount said "
                       "it was pointing" if off is not None else ""))
            logger.warning("ASTAP: %s", note)
            return AstapResult(True, note)
    attempts = ", ".join(
        f"-r {r:g} -fov {'default' if f is None else 'auto' if f == 0 else f'{f:.3f}'}"
        for r, f in tried)
    context = (f"stars={'unknown' if stars is None else stars}, "
               f"db={'+'.join(f.upper() for f in families) or 'not detected'}, "
               f"tried {attempts}")
    if elongation is not None:
        context += f", elongation={elongation:.2f}"
    cause = _likely_solve_failure_cause(
        result.message, stars, elongation, bool(warning), blind_tried)
    message = (f"{result.message} [{context}]"
               + (f" {warning}" if warning else "")
               + (f" Likely cause: {cause}." if cause else ""))
    logger.error("Plate solve failed: %s", message)
    return AstapResult(False, message)


# A whole-sky search, tried once when the hinted solve finds nothing (#262).
_BLIND_SOLVE_RADIUS = 180.0
# Fewer stars than this and a blind search is unlikely to find the field.
_BLIND_SOLVE_MIN_STARS = 30
# Median star elongation (major/minor axis) above which stars are trailed.
_TRAILED_ELONGATION = 1.6


def _isolate_peak_component(cut: np.ndarray, floor: float,
                            r: int) -> Optional[np.ndarray]:
    """The star at the centre of a square cutout, with neighbours masked out.

    Pixels count when they are above floor and above a fifth of the peak,
    so the wings of a bright star do not join it to a neighbour. Only the
    component connected to the centre peak is kept. None when that
    component reaches the cutout edge: it is blended with something and
    its shape says nothing about tracking (#262).
    """
    keep = cut > max(floor, 0.2 * float(cut[r, r]))
    if not keep[r, r]:
        return None
    comp = np.zeros_like(keep)
    comp[r, r] = True
    while True:
        grown = comp.copy()
        grown[1:, :] |= comp[:-1, :]
        grown[:-1, :] |= comp[1:, :]
        grown[:, 1:] |= comp[:, :-1]
        grown[:, :-1] |= comp[:, 1:]
        grown &= keep
        if np.array_equal(grown, comp):
            break
        comp = grown
    if comp[0, :].any() or comp[-1, :].any() or comp[:, 0].any() or comp[:, -1].any():
        return None
    return np.where(comp, cut, 0.0)


def _median_star_elongation(fits_path: str) -> Optional[float]:
    """Median major/minor axis ratio of the brightest stars, or None.

    Round stars give about 1.0; a mount that is not tracking smears them
    into lines that ASTAP's star matching cannot use (#262, #261).
    """
    try:
        data = np.asarray(fits.getdata(fits_path, ignore_missing_simple=True),
                          dtype=float)
        while data.ndim > 2:
            data = data[0]
        if data.ndim != 2 or min(data.shape) < 40:
            return None
        median = float(np.median(data))
        # Robust noise from the median absolute deviation: trails would
        # inflate a plain standard deviation.
        std = 1.4826 * float(np.median(np.abs(data - median)))
        if not std > 0:
            return None
        sub = data - median
        # Local maxima well above the noise. A peak detector, not a PSF
        # fitter: a star finder tuned for round stars rejects the trailed
        # ones this is meant to catch.
        r = 10
        core = sub[1:-1, 1:-1]
        peak = core > 10.0 * std
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy or dx:
                    peak &= core >= sub[1 + dy:sub.shape[0] - 1 + dy,
                                        1 + dx:sub.shape[1] - 1 + dx]
        ys, xs = np.nonzero(peak)
        ys, xs = ys + 1, xs + 1
        order = np.argsort(sub[ys, xs])[::-1]
        h, w = sub.shape
        taken = []
        ratios = []
        yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
        for k in order:
            if len(ratios) >= 25:
                break
            iy, ix = int(ys[k]), int(xs[k])
            if not (r <= ix < w - r and r <= iy < h - r):
                continue
            if any(abs(iy - ty) <= 2 * r and abs(ix - tx) <= 2 * r
                   for ty, tx in taken):
                continue
            taken.append((iy, ix))
            cut = sub[iy - r:iy + r + 1, ix - r:ix + r + 1]
            # Keep only this star: the pixels connected to its peak above a
            # cut that rises with its brightness, so a neighbour inside the
            # window (or its wings bridging the gap) is not averaged in.
            cut = _isolate_peak_component(cut, 3.0 * std, r)
            if cut is None:
                continue
            tot = float(cut.sum())
            if tot <= 0:
                continue
            mx = float((cut * xx).sum() / tot)
            my = float((cut * yy).sum() / tot)
            sxx = float((cut * (xx - mx) ** 2).sum() / tot)
            syy = float((cut * (yy - my) ** 2).sum() / tot)
            sxy = float((cut * (xx - mx) * (yy - my)).sum() / tot)
            half_tr = (sxx + syy) / 2.0
            root = math.sqrt(max(((sxx - syy) / 2.0) ** 2 + sxy ** 2, 0.0))
            lmax, lmin = half_tr + root, half_tr - root
            if lmin <= 0:
                continue
            ratios.append(math.sqrt(lmax / lmin))
        if len(ratios) < 3:
            # A trail longer than the window never isolates, so a frame of
            # long trails lands here with no reading at all (#149, #261).
            return _autocorr_elongation(data)
        return float(np.median(ratios))
    except Exception as exc:
        logger.debug("Star elongation for solve diagnostics failed: %s", exc)
        return None


#: Half-width in pixels of the autocorrelation window read by
#: _autocorr_elongation. A 90 px trail still shows as a long ridge inside it.
_AUTOCORR_WINDOW_PX = 40
#: The ridge is the part of the autocorrelation above this fraction of its
#: zero-lag value. Lower keeps a long faint trail joined to the centre.
_AUTOCORR_RIDGE_FRACTION = 0.1


def _autocorr_elongation(data: np.ndarray) -> Optional[float]:
    """Long over short axis of the frame's light as a whole, or None.

    For frames where no star stands alone: a mount that does not track at
    all draws trails of 40-90 px in 10 s (#149, #261), longer than the
    per-star window, and their light is too thin for a 10-sigma peak. The
    autocorrelation of all the light adds every trail together, so its
    central ridge is as long as one trail. Still frames read about 1.0, a
    20 px trail about 4.5 and a 90 px trail 12 or more.
    """
    try:
        from scipy import ndimage

        data = np.asarray(data, dtype=np.float32)
        half = _AUTOCORR_WINDOW_PX
        if data.ndim != 2 or min(data.shape) < 4 * half:
            return None
        # A 3x3 median drops hot pixels and cosmic rays and keeps stars.
        data = ndimage.median_filter(data, size=3)
        # Coarse background (sky glow, gradients) from an 8x subsample.
        bg = ndimage.median_filter(data[::8, ::8], size=9, mode="nearest")
        bg = ndimage.zoom(bg, 8, order=1)
        bg = np.pad(bg, ((0, max(0, data.shape[0] - bg.shape[0])),
                         (0, max(0, data.shape[1] - bg.shape[1]))), mode="edge")
        sub = data - bg[:data.shape[0], :data.shape[1]]
        std = 1.4826 * float(np.median(np.abs(sub - np.median(sub))))
        if not std > 0:
            return None
        # Light comes in groups of pixels that rise well above the noise;
        # noise specks don't, and on a frame with no light they are all
        # there is.
        labels, n = ndimage.label(sub > 3.0 * std, structure=np.ones((3, 3)))
        if n == 0:
            return None
        sizes = np.bincount(labels.ravel())
        peaks = np.zeros(n + 1)
        peaks[1:] = ndimage.maximum(sub, labels, index=np.arange(1, n + 1))
        keep = (sizes >= 4) & (peaks > 5.0 * std)
        keep[0] = False
        lit = keep[labels]
        if np.count_nonzero(lit) < 50:
            return None
        # One bright star must not stand in for the whole field.
        light = np.clip(np.where(lit, sub, 0.0), 0.0, 50.0 * std)
        spec = np.fft.rfft2(light)
        ac = np.fft.fftshift(np.fft.irfft2(spec * np.conj(spec), s=light.shape))
        cy, cx = ac.shape[0] // 2, ac.shape[1] // 2
        win = ac[cy - half:cy + half + 1, cx - half:cx + half + 1]
        win = win - float(np.median(win[[0, -1], :]))
        centre = float(win[half, half])
        if not centre > 0:
            return None
        ridge_labels, _ = ndimage.label(win > _AUTOCORR_RIDGE_FRACTION * centre)
        ridge = np.where(ridge_labels == ridge_labels[half, half], win, 0.0)
        tot = float(ridge.sum())
        yy, xx = np.mgrid[-half:half + 1, -half:half + 1]
        sxx = float((ridge * xx ** 2).sum() / tot)
        syy = float((ridge * yy ** 2).sum() / tot)
        sxy = float((ridge * xx * yy).sum() / tot)
        half_tr = (sxx + syy) / 2.0
        root = math.sqrt(max(((sxx - syy) / 2.0) ** 2 + sxy ** 2, 0.0))
        lmax, lmin = half_tr + root, half_tr - root
        if lmin <= 0:
            return None
        return float(math.sqrt(lmax / lmin))
    except Exception as exc:
        logger.debug("Autocorrelation elongation failed: %s", exc)
        return None


def _solved_offset_from_hint(fits_path: str, ra_deg: float,
                             dec_deg: float) -> Optional[float]:
    """Degrees between the solved field centre and the pointing hint."""
    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            hdr = hdul[0].header
            ra0, dec0 = float(hdr["CRVAL1"]), float(hdr["CRVAL2"])
        r1, d1, r2, d2 = map(math.radians, (ra0, dec0, ra_deg, dec_deg))
        cos_sep = (math.sin(d1) * math.sin(d2)
                   + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2))
        return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep))))
    except Exception:
        return None


def _likely_solve_failure_cause(message: Optional[str], stars: Optional[int],
                                elongation: Optional[float],
                                coverage_warned: bool,
                                blind_tried: bool) -> Optional[str]:
    """One plain reason a solve failed, from what the frame shows (#262)."""
    text = str(message or "").lower()
    if "timed out" in text or "access violation" in text or "not found at" in text:
        return None  # the message already says what happened
    if stars is not None and stars < 15:
        return (f"only {stars} stars were detected, so the frame is too empty "
                "to match: check for cloud, dew, a closed cover or focus")
    if elongation is not None and elongation >= _TRAILED_ELONGATION:
        return (f"the stars are trailed (median elongation {elongation:.1f}), "
                "so the mount was not tracking: check tracking and the mount's "
                "clock and site")
    if coverage_warned:
        return "the installed star database does not cover this field size"
    if blind_tried:
        return ("the frame has enough round stars but did not solve even "
                "without the pointing hint, so the plate scale is likely "
                "wrong: check photometry.pixel_scale for this camera")
    if stars is not None and stars >= _BLIND_SOLVE_MIN_STARS:
        return ("the frame has enough stars, so the pointing hint (the "
                "mount's reported position) is likely wrong")
    return None


def _invoke_astap(fits_path: str, ra_deg: float, dec_deg: float,
                  astap_path: str, search_radius: float,
                  fov_deg: Optional[float], db_dir) -> tuple[AstapResult, bool]:
    """One ASTAP CLI call: (result, whether it ran and found no solution)."""
    # ASTAP takes RA in decimal hours, SPD (South Polar Distance) in degrees
    ra_hours = ra_deg / 15.0
    spd      = 90.0 + dec_deg   # SPD = 90 + dec

    # Use the same lookup commissioning used to report the solver as present, so
    # a Finder-launched app with a minimal PATH still launches it.
    cmd = [
        resolve_solver(astap_path) or astap_path,
        "-f",   fits_path,
        "-ra",  f"{ra_hours:.6f}",
        "-spd", f"{spd:.4f}",
        "-r",   f"{float(search_radius):g}",  # int() turned 0.5 into 0
        "-update",              # write WCS into FITS header in-place
    ]
    # Seestar FITS carries no FOCALLEN/XPIXSZ, so ASTAP's auto field-of-view
    # (-fov 0) has nothing to work from and can fail or crawl. When the caller
    # knows the plate scale, pass the image-height FOV explicitly.
    if fov_deg is not None:
        cmd += ["-fov", f"{float(fov_deg):.4f}"]
    if db_dir is not None:
        cmd += ["-d", str(db_dir)]
    try:
        # A hard timeout is essential here: this call runs inside the
        # auto-centering background thread (src/dashboard.py
        # _run_centering_bg), and a hung subprocess with no timeout would
        # leave centering state stuck at running=True forever (issue #79).
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=90
        )
        if result.returncode == 0:
            logger.info("ASTAP plate solve succeeded")
            return AstapResult(True), False
        else:
            output = (result.stderr or result.stdout or "").strip()
            if "access violation" in output.lower():
                message = ("ASTAP crashed with an access violation; reinstall "
                           "NodeAgent or point photometry.astap_path at astap_cli")
                logger.error(message)
                return AstapResult(False, message), False
            # Keep ASTAP's verdict lines, not its search-progress log. The
            # verdict can share a line with the progress ticks.
            verdicts = re.findall(
                r"Only \d+ stars[^\n]*|No solution found![^\n]*|Error[^\n]*", output)
            detail = " ".join(dict.fromkeys(verdicts))[:150] or output[-150:]
            logger.error("ASTAP failed (rc=%d): %s", result.returncode, detail)
            message = f"ASTAP failed (rc={result.returncode}): {detail}" if detail \
                else f"ASTAP failed (rc={result.returncode})"
            # Issue #353: ASTAP exits 2 ("Only N stars found in image") when
            # too few stars match, which is also "ran and found nothing".
            # Counting only exit 1 skipped the retry and the blind fallback.
            ran_no_solution = result.returncode == 1 or (
                result.returncode == 2 and ("no solution" in output.lower()
                                            or "stars found" in output.lower()))
            return AstapResult(False, message), ran_no_solution
    except FileNotFoundError:
        message = (
            f"ASTAP not found at '{astap_path}'. Download from "
            "https://www.hnsky.org/astap.htm and set photometry.astap_path "
            "in config.yaml"
        )
        logger.error(message)
        return AstapResult(False, message), False
    except subprocess.TimeoutExpired:
        # Name the binary: an operator looking at a stuck solve on an
        # unattended Mac has no other way to tell a GUI build (which waits for
        # input when a solve fails) from the bundled astap_cli (issue #206).
        solver_used = resolve_solver(astap_path) or astap_path
        message = (f"ASTAP timed out after 90 s (solver: {solver_used}). "
                   "If an ASTAP error dialog is open, the solver crashed: a "
                   "GUI build waits for input when a solve fails, astap_cli "
                   "does not")
        logger.error(message)
        return AstapResult(False, message), False
    except Exception as exc:
        message = f"ASTAP error: {exc}"
        logger.error(message)
        return AstapResult(False, message), False


# ── Step 3 helpers: FWHM estimation ───────────────────────────────────────────

def _target_field_sources(
    background_subtracted: np.ndarray, bkg_std: float, fwhm_px: float,
    aperture_x: float, aperture_y: float,
) -> tuple[int | None, float | None]:
    """Count detected stars and measure the nearest centroid to the aperture."""
    if not math.isfinite(bkg_std) or bkg_std <= 0:
        return None, None
    try:
        from photutils.detection import DAOStarFinder

        finder = DAOStarFinder(fwhm=fwhm_px, threshold=5.0 * bkg_std,
                               exclude_border=True)
        detections = finder(background_subtracted)
        if detections is None or len(detections) == 0:
            return 0, None
        x_col = "x_centroid" if "x_centroid" in detections.colnames else "xcentroid"
        y_col = "y_centroid" if "y_centroid" in detections.colnames else "ycentroid"
        offsets = np.hypot(detections[x_col] - aperture_x, detections[y_col] - aperture_y)
        return len(detections), float(np.min(offsets))
    except Exception as exc:
        logger.debug("Target aperture source diagnostics failed: %s", exc)
        return None, None


def _estimate_fwhm(data: np.ndarray, fallback_px: float = 4.0, *,
                   min_sources: int = 1) -> float:
    """
    Estimate image FWHM in pixels using DAOStarFinder on bright, non-saturated
    stars, then Gaussian PSF fits (photutils.psf.fit_fwhm) on each star, with
    second-moment Gaussians on 21×21 stamps as the fallback estimator.

    The moment estimator is exact on noise-free data but biased high on real
    frames: sky noise in the stamp wings is rectified by the zero clip and
    inflates the second moment (measured ×2 at Seestar-like S/N), which in turn
    doubles the aperture radius and degrades SNR.  The PSF fit does not share
    that bias; the moment path remains for older photutils without fit_fwhm.

    ``fallback_px`` is the last-resort PSF width used when no sources can be
    measured.  It is derived per-telescope from the pixel scale (see
    ``telescope_specs.derive_params``); the default 4.0 px matches the Seestar
    S50 (f/5) at typical seeing.

    ``min_sources`` is the fewest detected stars worth measuring; with fewer,
    ``fallback_px`` is returned.  Autofocus raises it so a frame with one or
    two stray detections does not count as a measurement.
    """
    try:
        from photutils.detection import DAOStarFinder
        from astropy.stats import sigma_clipped_stats

        _, median, std = sigma_clipped_stats(data, sigma=3.0)
        if std <= 0:
            return fallback_px

        daofind = DAOStarFinder(fwhm=5.0, threshold=7.0 * std, exclude_border=True)
        sources = daofind(data - median)
        if sources is None or len(sources) < max(1, min_sources):
            logger.debug("DAOStarFinder found %d source(s) — using fallback FWHM %.1f px",
                         0 if sources is None else len(sources), fallback_px)
            return fallback_px

        # Sort by peak flux; skip top 10% (possibly saturated) and bottom 50%
        sources.sort("peak")
        n = len(sources)
        lo = max(0, n // 2)
        hi = max(lo + 1, int(n * 0.9))
        subset = sources[lo:hi]

        # Support both old ('xcentroid') and new ('x_centroid') photutils column names
        x_col = "x_centroid" if "x_centroid" in sources.colnames else "xcentroid"
        y_col = "y_centroid" if "y_centroid" in sources.colnames else "ycentroid"

        # Preferred estimator: per-star Gaussian PSF fit
        try:
            from photutils.psf import fit_fwhm
            xy = [(float(row[x_col]), float(row[y_col])) for row in subset[:12]]
            if xy:
                fitted = np.atleast_1d(fit_fwhm(data - median, xypos=xy, fit_shape=15))
                fitted = fitted[np.isfinite(fitted)]
                fitted = fitted[(fitted > 1.0) & (fitted < 25.0)]
                if len(fitted) >= 3:
                    return float(np.median(fitted))
        except ImportError:
            pass  # photutils < 1.12 — use the moment estimator below
        except Exception as exc:
            logger.debug("PSF-fit FWHM failed (%s) — using moment estimator", exc)

        fwhms = []
        half = 10  # stamp half-size
        for row in subset[:12]:
            x0 = int(row[x_col])
            y0 = int(row[y_col])
            xs, xe = max(0, x0 - half), min(data.shape[1], x0 + half + 1)
            ys, ye = max(0, y0 - half), min(data.shape[0], y0 + half + 1)
            stamp = data[ys:ye, xs:xe].copy() - median
            np.clip(stamp, 0, None, out=stamp)

            total = float(stamp.sum())
            if total <= 0:
                continue

            # Second-moment FWHM along each axis
            col_s = stamp.sum(axis=0)
            row_s = stamp.sum(axis=1)
            xi = np.arange(col_s.size, dtype=float)
            yi = np.arange(row_s.size, dtype=float)

            xm = float(np.dot(xi, col_s) / col_s.sum()) if col_s.sum() > 0 else half
            ym = float(np.dot(yi, row_s) / row_s.sum()) if row_s.sum() > 0 else half

            sx2 = float(np.dot((xi - xm) ** 2, col_s) / col_s.sum()) if col_s.sum() > 0 else 4.0
            sy2 = float(np.dot((yi - ym) ** 2, row_s) / row_s.sum()) if row_s.sum() > 0 else 4.0

            fwhm = 2.355 * math.sqrt(max((sx2 + sy2) / 2.0, 0.5))
            if 1.5 < fwhm < 25.0:
                fwhms.append(fwhm)

        if not fwhms:
            return fallback_px
        return float(np.median(fwhms))

    except Exception as exc:
        logger.warning("FWHM estimation failed: %s — using fallback %.1f px", exc, fallback_px)
        return fallback_px


# ── Step 4 helpers: comparison star queries ───────────────────────────────────

def _gather_comparison_stars(
    target_name: str,
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
    catalogs,
    target_count: int,
    comparison_star_file: str = "",
    vsp_timeout_s: float = 60.0,
) -> list:
    """
    Query the configured catalogs in order, accumulating de-duplicated
    comparison stars until ``target_count`` is reached or the list is exhausted.

    Recognised catalog names: "aavso", "apass", "atlas", "gaia", and "file"
    (a frozen local JSON catalog — see _get_comparison_stars_file — used for
    offline validation runs and network-free reprocessing with a pinned,
    auditable comparison sequence).  Unknown names are skipped with a warning.
    Order matters — earlier catalogs win on duplicates, so list
    curated/most-reliable photometry first.

    A timeout or empty result from an earlier catalog (e.g. AAVSO VSP) never
    aborts the chain — later catalogs such as APASS/Gaia still run.
    """
    comp_stars: list = []
    for raw in catalogs:
        cat = str(raw).strip().lower()
        if len(comp_stars) >= target_count:
            break
        try:
            if cat == "file":
                new = _get_comparison_stars_file(
                    comparison_star_file, ra_deg, dec_deg,
                    field_radius_deg, mag_limit)
            elif cat == "aavso":
                new = _get_comparison_stars_aavso(
                    target_name, ra_deg, dec_deg, field_radius_deg, mag_limit,
                    timeout_s=vsp_timeout_s)
            elif cat == "apass":
                new = _get_comparison_stars_apass(
                    ra_deg, dec_deg, field_radius_deg, mag_limit)
            elif cat == "atlas":
                new = _get_comparison_stars_atlas(
                    ra_deg, dec_deg, field_radius_deg, mag_limit)
            elif cat == "gaia":
                new = _get_comparison_stars_gaia(
                    ra_deg, dec_deg, field_radius_deg, mag_limit)
            else:
                logger.warning("Unknown comparison catalog '%s' — skipping", cat)
                continue
        except Exception as exc:
            # Timeout / network / parse errors must not stop APASS/Gaia.
            logger.warning("Comparison catalog '%s' query failed: %s — continuing",
                           cat, exc)
            continue

        if not new:
            logger.info("Catalog %s: no stars — continuing to next catalog", cat)
            continue

        before = len(comp_stars)
        comp_stars = _merge_comp_stars(comp_stars, new)
        logger.info("Catalog %s: +%d unique (%d total)",
                    cat, len(comp_stars) - before, len(comp_stars))

    return comp_stars


def _merge_comp_stars(existing: list, new: list, sep_arcsec: float = 5.0) -> list:
    """
    Append ``new`` comparison stars to ``existing``, dropping any within
    ``sep_arcsec`` of one already kept. The RA threshold is scaled by cos(dec)
    so the match radius stays circular on the sky at high declination.
    """
    out = list(existing)
    coords = [(c["ra_deg"], c["dec_deg"]) for c in out]
    thr_deg = sep_arcsec / 3600.0
    for s in new:
        cos_dec = math.cos(math.radians(s["dec_deg"]))
        duplicate = any(
            abs((s["ra_deg"] - er) * cos_dec) < thr_deg and abs(s["dec_deg"] - ed) < thr_deg
            for er, ed in coords
        )
        if not duplicate:
            out.append(s)
            coords.append((s["ra_deg"], s["dec_deg"]))
    return out


def _get_comparison_stars_file(
    path: str,
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
) -> list:
    """
    Load comparison stars from a frozen local JSON catalog (no network).

    The file is a JSON list of objects with at least ra_deg, dec_deg, mag_v;
    optional auid, mag_err (default 0.05), source (default "file").  Entries
    outside ``field_radius_deg`` of the target or fainter than ``mag_limit``
    are skipped, so one catalog file can serve several nearby fields.

    This backend exists for (a) deterministic offline validation runs and
    (b) reprocessing real data with a pinned, auditable comparison sequence.
    """
    if not path:
        logger.warning("Catalog 'file' listed but photometry.comparison_star_file is not set")
        return []
    import json as _json
    try:
        with open(path, "r", encoding="utf-8") as fh:
            entries = _json.load(fh)
    except Exception as exc:
        logger.warning("Cannot read comparison star file %s: %s", path, exc)
        return []
    if not isinstance(entries, list):
        logger.warning("Comparison star file %s is not a JSON list", path)
        return []

    comp_stars = []
    cos_dec = math.cos(math.radians(dec_deg))
    for e in entries:
        try:
            e_ra, e_dec = float(e["ra_deg"]), float(e["dec_deg"])
            mag_v = float(e["mag_v"])
        except (KeyError, TypeError, ValueError):
            continue
        sep2 = ((e_ra - ra_deg) * cos_dec) ** 2 + (e_dec - dec_deg) ** 2
        if sep2 > field_radius_deg ** 2 or mag_v > mag_limit:
            continue
        comp_stars.append({
            "auid":    str(e.get("auid", "")),
            "ra_deg":  e_ra,
            "dec_deg": e_dec,
            "mag_v":   mag_v,
            "mag_err": float(e.get("mag_err", 0.05) or 0.05),
            "source":  str(e.get("source", "file")),
        })
    logger.info("File catalog %s: %d comparison stars", os.path.basename(path), len(comp_stars))
    return comp_stars


def _vsp_coord_to_deg(s, is_ra: bool) -> float:
    """Parse VSP RA/Dec which may be sexagesimal or decimal degrees."""
    text = str(s).strip()
    if ":" not in text:
        # Current VSP JSON returns decimal degrees when not sexagesimal.
        return float(text)
    parts = text.split(":")
    d = abs(float(parts[0]))
    m = float(parts[1]) if len(parts) > 1 else 0.0
    sec = float(parts[2]) if len(parts) > 2 else 0.0
    val = d + m / 60.0 + sec / 3600.0
    if is_ra:
        val *= 15.0  # hours → degrees
    elif text.startswith("-"):
        val = -val
    return val


def _get_comparison_stars_aavso(
    target_name: str,
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
    timeout_s: float = 60.0,
) -> list:
    """
    Query the AAVSO Variable Star Plotter (VSP) API for comparison stars.
    Returns a list of dicts with ra_deg, dec_deg, mag_v, mag_err.

    ``timeout_s`` defaults to 60s (was 15s, then 45s) — app.aavso.org is often slow for
    busy charts like SS Cyg. Per-attempt timeouts/errors continue to the next
    attempt (star name → RA/Dec); a total miss returns [] so the gather chain
    can fall through to APASS/Gaia.
    """
    try:
        import requests
    except ImportError:
        logger.warning("requests not installed — cannot query AAVSO VSP")
        return []

    # VSP rejects oversized FOVs (HTTP 400). Clamp to the documented useful range.
    fov_arcmin = int(round(field_radius_deg * 2 * 60))
    fov_arcmin = max(15, min(fov_arcmin, 180))
    # Current host is app.aavso.org; the legacy www.../apps/vsp path 400s.
    url = "https://app.aavso.org/vsp/api/chart/"
    timeout_s = max(5.0, float(timeout_s))

    def _query(params: dict):
        resp = requests.get(url, params=params, timeout=timeout_s)
        return resp

    # Prefer star name when given; on 400 (unknown exoplanet etc.) fall back
    # to the field centre so comparison stars still resolve (issue #69).
    # Never send star='' / whitespace — VSP returns HTTP 400 for an empty
    # star param (issue #81 / NodeAgent 1.0.63 Starfront logs).
    # Timeouts are per-attempt: a hung star= query must not skip the RA/Dec
    # attempt (Starfront SS Cyg / AUID 000-BCP-220 same-night wall).
    attempts = []
    star = str(target_name or "").strip()
    if star:
        attempts.append({"star": star, "fov": fov_arcmin,
                         "maglimit": mag_limit, "format": "json"})
    attempts.append({"ra": ra_deg, "dec": dec_deg, "fov": fov_arcmin,
                     "maglimit": mag_limit, "format": "json"})
    payload = None
    last_status = None
    for params in attempts:
        try:
            resp = _query(params)
            last_status = resp.status_code
            if resp.status_code == 200:
                payload = resp.json()
                break
            logger.warning(
                "AAVSO VSP request failed: HTTP %s url=%s params=%s body=%r",
                resp.status_code,
                getattr(resp, "url", None) or url,
                {k: params[k] for k in params if k != "format"},
                str(getattr(resp, "text", "") or "")[:1200],
            )
        except Exception as exc:
            # requests.Timeout / ConnectionError / etc. — try next attempt.
            logger.warning(
                "AAVSO VSP request failed (timeout=%.0fs) for params=%s: %s",
                timeout_s,
                {k: params[k] for k in params if k != "format"},
                exc,
            )
            continue
    if payload is None:
        logger.warning("AAVSO VSP gave no chart (last HTTP %s)", last_status)
        return []

    def _sexa_to_deg(s: str, is_ra: bool) -> float:
        return _vsp_coord_to_deg(s, is_ra=is_ra)

    comp_stars = []
    for star in payload.get("photometry", []):
        try:
            ra_s  = _sexa_to_deg(star["ra"],  is_ra=True)
            dec_s = _sexa_to_deg(star["dec"], is_ra=False)
        except (KeyError, ValueError, TypeError):
            continue
        bands = {b["band"]: b for b in star.get("bands", [])}
        # Prefer V, fall back to B, then R
        for band_key in ("V", "B", "R"):
            if band_key in bands:
                try:
                    # VSP API uses 'mag' and 'error' (not 'magnitude'/'uncertainty')
                    mag = float(bands[band_key].get("mag") or bands[band_key].get("magnitude"))
                    mag_err = float(bands[band_key].get("error") or bands[band_key].get("uncertainty") or 0.05)
                except (TypeError, ValueError):
                    continue
                if mag > mag_limit:
                    break
                comp_stars.append({
                    "auid":    star.get("auid", ""),
                    "ra_deg":  ra_s,
                    "dec_deg": dec_s,
                    "mag_v":   mag,
                    "mag_err": mag_err,
                    "source":  f"aavso_{band_key}",
                })
                break

    logger.info("AAVSO VSP: %d comparison stars for '%s'", len(comp_stars), target_name)
    return comp_stars


def _get_comparison_stars_gaia(
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
    n_max: int = 15,
) -> list:
    """
    Query Gaia DR3 via astroquery for comparison stars.
    Uses G-band magnitude as a proxy for V (accurate to ~0.1–0.2 mag for
    solar-type stars; sufficient for broadband CV photometry).
    """
    try:
        from astroquery.gaia import Gaia
        import astropy.units as u
    except ImportError:
        logger.warning("astroquery not installed — cannot query Gaia")
        return []

    coord  = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
    radius = field_radius_deg * u.deg

    try:
        Gaia.MAIN_GAIA_TABLE = "gaiadr3.gaia_source"
        Gaia.ROW_LIMIT = n_max * 3  # oversample; we'll filter
        # radius is keyword-only in current astroquery (coordinate, *, radius=...).
        # Passing it positionally raises:
        #   cone_search_async() takes 2 positional arguments but 3 were given
        # which wiped the Gaia fallback and left "No comparison stars" (issue #69).
        try:
            j = Gaia.cone_search_async(coord, radius=radius)
        except TypeError:
            j = Gaia.cone_search_async(coord, radius)
        results = j.get_results()
    except Exception as exc:
        logger.warning("Gaia cone search failed: %s", exc)
        return []

    if results is None or len(results) == 0:
        return []

    # Filter out saturated, variable, or faint stars
    try:
        mask = (
            (results["phot_g_mean_mag"] < mag_limit) &
            (results["phot_g_mean_mag"] > 8.0) &
            (results["phot_g_mean_flux_over_error"] > 50)   # good S/N
        )
        results = results[mask]
    except Exception:
        pass

    results.sort("phot_g_mean_mag")

    comp_stars = []
    for row in results[:n_max]:
        try:
            g_mag = float(row["phot_g_mean_mag"])
            bp_rp = None

            # Evans et al. 2018 (A&A 616, A4) G→V transformation using BP-RP color.
            # V = G - (c0 + c1*(BP-RP) + c2*(BP-RP)^2)
            # Valid range: -0.5 < BP-RP < 2.75
            try:
                bp_rp = float(row["bp_rp"])
                if -0.5 <= bp_rp <= 2.75:
                    v_mag   = g_mag - (-0.01760 - 0.006860 * bp_rp - 0.1732 * bp_rp ** 2)
                    mag_err = 0.05   # residual scatter on the Evans relation (~0.03–0.05 mag)
                else:
                    # Out of calibration range — use G as-is with larger uncertainty
                    v_mag   = g_mag
                    mag_err = 0.20
            except (TypeError, ValueError, KeyError):
                v_mag   = g_mag
                mag_err = 0.15   # no color info; G→V offset unknown

            comp_stars.append({
                "auid":    str(row["source_id"]),
                "ra_deg":  float(row["ra"]),
                "dec_deg": float(row["dec"]),
                "mag_v":   v_mag,
                "mag_err": mag_err,
                "source":  "gaia_dr3",
                "color":   bp_rp,
                "color_band": "BP-RP",
            })
        except Exception:
            continue

    logger.info("Gaia DR3: %d comparison stars", len(comp_stars))
    return comp_stars


def _get_comparison_stars_apass(
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
    n_max: int = 25,
) -> list:
    """
    Query APASS DR9 (Vizier II/336/apass9) for comparison stars.

    APASS reports Johnson V directly (to V≈17) over the whole sky, so it needs no
    colour transformation and stays dense at high declination where Tycho-2 and
    AAVSO sequences run out — exactly the regime where Gaia's G→V conversion adds
    avoidable scatter.
    """
    try:
        from astroquery.vizier import Vizier
        import astropy.units as u
    except ImportError:
        logger.warning("astroquery not installed — cannot query APASS")
        return []

    cols = ["RAJ2000", "DEJ2000", "Vmag", "e_Vmag", "Bmag", "e_Bmag"]
    try:
        from astroquery.vizier import conf as _viz_conf
        # Stale mirrors redirect to HTML/docs (astropy_icon.png 404s) instead of
        # VOTables — pin the CDS host (issue #69).
        _viz_conf.server = "vizier.cds.unistra.fr"
    except Exception:
        pass
    viz = Vizier(columns=cols,
                 column_filters={"Vmag": f">8.0 && <{mag_limit}"})
    viz.ROW_LIMIT = n_max * 3
    try:
        viz.TIMEOUT = 60
    except Exception:
        pass
    coord = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)

    try:
        result = viz.query_region(coord, radius=field_radius_deg * u.deg,
                                  catalog=["II/336/apass9"])
    except Exception as exc:
        # Astroquery may wrap the HTTP response; preserve its details when
        # available, and always identify the VizieR endpoint being queried.
        response = getattr(exc, "response", None)
        if response is None:
            for cause in (getattr(exc, "__cause__", None),
                          getattr(exc, "__context__", None)):
                response = getattr(cause, "response", None) if cause else None
                if response is not None:
                    break
        logger.warning(
            "APASS Vizier query failed: url=%s status=%s body=%r error=%s",
            getattr(response, "url", None) or
            "https://vizier.cds.unistra.fr/viz-bin/votable",
            getattr(response, "status_code", None),
            str(getattr(response, "text", "") or "")[:1200],
            exc,
        )
        return []

    if not result or len(result) == 0:
        return []
    table = result[0]

    comp_stars = []
    for row in table:
        try:
            if _masked(row, "Vmag"):
                continue
            v_mag = float(row["Vmag"])
            if not (8.0 < v_mag < mag_limit):
                continue
            mag_err = 0.05 if _masked(row, "e_Vmag") else float(row["e_Vmag"])
            comp_stars.append({
                "auid":    "",
                "ra_deg":  float(row["RAJ2000"]),
                "dec_deg": float(row["DEJ2000"]),
                "mag_v":   v_mag,
                "mag_err": max(mag_err, 0.01),
                "source":  "apass_dr9",
                "color":   (float(row["Bmag"]) - v_mag)
                           if not _masked(row, "Bmag") else None,
                "color_band": "B-V",
            })
        except (TypeError, ValueError, KeyError):
            continue

    comp_stars.sort(key=lambda c: c["mag_v"])
    comp_stars = comp_stars[:n_max]
    logger.info("APASS DR9: %d comparison stars", len(comp_stars))
    return comp_stars


def _get_comparison_stars_atlas(
    ra_deg: float,
    dec_deg: float,
    field_radius_deg: float,
    mag_limit: float,
    n_max: int = 25,
) -> list:
    """
    Query ATLAS-REFCAT2 (Vizier J/ApJ/867/105/refcat2) for comparison stars.

    REFCAT2 is an all-sky catalog complete to m≈19 in Sloan g,r,i — far deeper
    than APASS. It reports Sloan magnitudes, so V is synthesised from g,r with
    the Lupton (2005) transformation V = g − 0.5784·(g−r) − 0.0038 (σ≈0.02 mag),
    making it the best fallback for sparse, high-declination fields.
    """
    try:
        from astroquery.vizier import Vizier
        import astropy.units as u
    except ImportError:
        logger.warning("astroquery not installed — cannot query ATLAS-REFCAT2")
        return []

    cols = ["RA_ICRS", "DE_ICRS", "gmag", "rmag"]
    try:
        from astroquery.vizier import conf as _viz_conf
        _viz_conf.server = "vizier.cds.unistra.fr"
    except Exception:
        pass
    viz = Vizier(columns=cols, column_filters={"gmag": f">8.0 && <{mag_limit + 1.0}"})
    viz.ROW_LIMIT = n_max * 4
    try:
        viz.TIMEOUT = 60
    except Exception:
        pass
    coord = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)

    # CDS can return 404 for its VOTable endpoint while the catalog itself
    # remains available. Retry that endpoint failure against the Harvard mirror
    # before treating this catalog as unavailable.
    result = None
    query_error = None
    mirrors = [viz.VIZIER_SERVER, "vizier.cfa.harvard.edu"]
    for mirror in dict.fromkeys(mirrors):
        viz.VIZIER_SERVER = mirror
        try:
            query_kwargs = {
                "radius": field_radius_deg * u.deg,
                "catalog": ["J/ApJ/867/105/refcat2"],
            }
            query_async = getattr(viz, "query_region_async", None)
            if query_async is not None:
                # The async API exposes the raw HTTP response. Check status
                # before parsing, since older astroquery can return None for
                # HTTP failures without raising.
                response = query_async(coord, **query_kwargs)
                status = getattr(response, "status_code", None)
                if status is not None and not 200 <= status < 300:
                    response.raise_for_status()
                result = viz._parse_result(response)
                if result is None or isinstance(result, str):
                    error = RuntimeError(
                        f"Could not parse VizieR response from {mirror}")
                    error.response = response
                    raise error
            else:
                # Compatibility with simple clients that only expose the
                # synchronous query method.
                result = viz.query_region(coord, **query_kwargs)
                if result is None:
                    raise RuntimeError(
                        f"VizieR returned no response from {mirror}")
            query_error = None
            break
        except Exception as exc:
            query_error = exc
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 404:
                break

    if query_error is not None:
        response = getattr(query_error, "response", None)
        body = getattr(response, "text", "") or ""
        logger.warning(
            "ATLAS-REFCAT2 Vizier query failed: %s; response body: %s",
            query_error, body[:2000])
        return []

    if not result or len(result) == 0:
        return []
    table = result[0]

    comp_stars = []
    for row in table:
        try:
            if _masked(row, "gmag") or _masked(row, "rmag"):
                continue
            g = float(row["gmag"])
            r = float(row["rmag"])
            v_mag = g - 0.5784 * (g - r) - 0.0038   # Lupton 2005 g,r → Johnson V
            if not (8.0 < v_mag < mag_limit):
                continue
            comp_stars.append({
                "auid":    "",
                "ra_deg":  float(row["RA_ICRS"]),
                "dec_deg": float(row["DE_ICRS"]),
                "mag_v":   v_mag,
                "mag_err": 0.05,   # transformation residual + catalog photometry
                "source":  "atlas_refcat2",
                "color":   g - r,
                "color_band": "g-r",
            })
        except (TypeError, ValueError, KeyError):
            continue

    comp_stars.sort(key=lambda c: c["mag_v"])
    comp_stars = comp_stars[:n_max]
    logger.info("ATLAS-REFCAT2: %d comparison stars", len(comp_stars))
    return comp_stars


def _masked(row, col: str) -> bool:
    """True if a Vizier table cell is missing/masked (so it should be skipped)."""
    try:
        value = row[col]
    except (KeyError, IndexError):
        return True
    if value is None or value is np.ma.masked:
        return True
    try:
        return bool(np.ma.is_masked(value)) or bool(np.isnan(float(value)))
    except (TypeError, ValueError):
        return False


# ── Step 5 helpers: aperture photometry ───────────────────────────────────────

def _aperture_photometry(
    data: np.ndarray,
    positions: list,          # [(x, y), ...]  pixel coords
    ap_radius: float,
    ann_inner: float,
    ann_outer: float,
    read_noise: float = 5.0,  # in electrons
    gain: float = 1.0,        # e⁻/ADU
    bayer_smoothed: bool = False,
) -> tuple:
    """
    Measure background-subtracted flux at each position.

    ``bayer_smoothed`` says the frame went through bayer_luminance, so
    neighbouring pixels share noise (see _bayer_sum_variance_factor).

    Returns (fluxes, flux_errors) as numpy arrays, or (None, None) on failure.
    """
    try:
        from photutils.aperture import (
            CircularAperture, CircularAnnulus, aperture_photometry as phot_ap,
        )
        from astropy.stats import sigma_clipped_stats

        apertures = CircularAperture(positions, r=ap_radius)
        annuli    = CircularAnnulus(positions, r_in=ann_inner, r_out=ann_outer)

        # Per-aperture sky background from sigma-clipped annulus median, and
        # the annulus scatter, which measures the per-pixel sky noise directly.
        bkg_per_px = np.zeros(len(positions))
        bkg_var_px = np.zeros(len(positions))
        for i, mask in enumerate(annuli.to_mask(method="center")):
            ann_data = mask.multiply(data)
            if ann_data is None:
                continue
            ann_1d = ann_data[mask.data > 0]
            if len(ann_1d) < 5:
                continue
            _, bkg_median, bkg_sd = sigma_clipped_stats(ann_1d, sigma=3.0)
            bkg_per_px[i] = float(bkg_median)
            bkg_var_px[i] = float(bkg_sd) ** 2

        phot_table = phot_ap(data, apertures)
        ap_area    = math.pi * ap_radius ** 2

        raw_sum    = np.array(phot_table["aperture_sum"], dtype=float)
        net_flux   = raw_sum - bkg_per_px * ap_area

        # CCD noise model in ADU²:
        #   sigma² = source_ADU / gain                [Poisson, converted to ADU]
        #          + N_pix * sky_var                   [sky + read noise per pixel]
        # with sky_var = sky_ADU / gain + (read_noise_e / gain)². read_noise
        # is in electrons; gain is e⁻/ADU.
        #
        # The CCD equation treats the whole annulus level as sky photons. In
        # an uncalibrated frame part of that level is the camera's bias
        # offset, which adds no Poisson noise, so under a dark sky the
        # equation can overstate the error several times over and push good
        # comparison stars below the SNR cut. The annulus scatter measures
        # the real per-pixel noise, so use it when it is the smaller of the
        # two; a star or hot pixel in the annulus only raises the scatter,
        # so this never shrinks the error below the measured noise.
        #
        # The scatter is per pixel. On a frame smoothed before photometry
        # (bayer_luminance averages overlapping 2x2 windows) neighbouring
        # pixels share noise: the per-pixel scatter drops about 4x while the
        # noise of an aperture sum does not, so scale the scatter back up
        # before comparing it with the CCD equation, which describes the
        # unsmoothed pixels and so already gives the aperture noise.
        sky_var_ccd = bkg_per_px / gain + (read_noise / gain) ** 2
        corr = _bayer_sum_variance_factor(ap_radius) if bayer_smoothed else 1.0
        sky_var_emp = bkg_var_px * corr
        sky_var = np.where((sky_var_emp > 0) & (sky_var_emp < sky_var_ccd),
                           sky_var_emp, sky_var_ccd)
        flux_var = np.maximum(net_flux, 0) / gain + ap_area * sky_var
        flux_errors = np.sqrt(np.maximum(flux_var, 1.0))

        return net_flux, flux_errors

    except Exception as exc:
        logger.error("Aperture photometry raised: %s", exc)
        return None, None


def _bayer_sum_variance_factor(ap_radius: float) -> float:
    """
    How much the noise variance of an aperture sum on a bayer_luminance frame
    exceeds the per-pixel variance times the pixel count.

    bayer_luminance replaces each pixel with the mean of an overlapping 2x2
    window, which cuts the per-pixel variance 4x while each raw pixel inside
    the aperture is still counted four times at a quarter weight. For an
    aperture covering N smoothed pixels, a raw pixel that falls in c of the
    windows adds (c/4)^2 of its variance, so the factor is sum(c^2) / (4 N):
    close to 4 for a large aperture and smaller for a small one, whose edge
    pixels are only partly counted.
    """
    r = max(float(ap_radius), 0.5)
    n = int(math.ceil(r)) * 2 + 3
    c0 = n // 2
    yy, xx = np.mgrid[:n, :n]
    ap = (np.hypot(xx - c0, yy - c0) <= r).astype(float)
    cover = ap.copy()
    cover[1:, :] += ap[:-1, :]
    cover[:, 1:] += ap[:, :-1]
    cover[1:, 1:] += ap[:-1, :-1]
    return float((cover ** 2).sum() / (4.0 * ap.sum()))


# ── Helper: BJD ───────────────────────────────────────────────────────────────

def _compute_bjd(header: dict, ra_deg: float, dec_deg: float, config: dict) -> float:
    """Backward-compatible wrapper around _compute_bjd_ex (BJD value only)."""
    bjd, _prov = _compute_bjd_ex(header, ra_deg, dec_deg, config)
    return bjd


def _compute_bjd_ex(header: dict, ra_deg: float, dec_deg: float,
                    config: dict) -> tuple:
    """
    Return (BJD_TDB, time_provenance) for the exposure mid-point.

    Steps:
      1. Parse DATE-OBS (UTC, start of exposure by FITS convention).
      2. Shift to the exposure mid-point using EXPTIME/EXPOSURE/LIVETIME —
         for a stacked Seestar frame integrating for minutes, timestamping the
         start instead of the mid-point is a systematic timing bias of half
         the integration (e.g. +2.5 min on a 5-min stack), which matters for
         exoplanet transits and eclipse timings.
      3. Convert the UTC timestamp to the TDB time scale.
      4. Add the light-travel time from the observatory to the solar-system
         barycenter for the target's direction (Time.light_travel_time).  This
         Rømer term is up to ±8.3 minutes and is what distinguishes BJD from a
         plain geocentric/topocentric JD.

    The observer's position on Earth contributes ≤21 ms to the correction, so
    when the observatory location is unknown we evaluate it at the geocenter —
    still far better than omitting the barycentric term entirely.  Falls back to
    JD(TDB) at the observer if the correction itself fails.

    time_provenance records how the timestamp was derived so each measurement
    can be audited: {"time_scale", "time_ref", "date_obs", "exptime_s",
    "barycentric", "hjd_utc"}.

    "hjd_utc" carries the same instant as HJD_UTC, because that is what AAVSO
    reporting needs — the Extended Format's #DATE= accepts JD, HJD or EXCEL,
    never BJD.  It is computed here, from the same parsed timestamp, rather
    than converted downstream from the BJD (see src/timescales.py).
    """
    date_obs = header.get("DATE-OBS", "")
    t = None
    if date_obs:
        s = str(date_obs).strip()
        # A timestamp carrying an explicit UTC offset must be *converted* to
        # UTC, never truncated — dropping a "+05:00" suffix silently shifted
        # the epoch by whole hours.
        if s.endswith("Z") or "+" in s[10:] or (len(s) > 19 and s[19:].lstrip("0123456789.").startswith("-")):
            try:
                from datetime import datetime as _dt, timezone as _tz
                dt = _dt.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(_tz.utc).replace(tzinfo=None)
                t = Time(dt, scale="utc")
            except Exception:
                t = None
        if t is None:
            for fmt in ("fits", "isot", "iso"):
                try:
                    t = Time(s, format=fmt, scale="utc")
                    break
                except Exception:
                    continue

    prov = {
        "time_scale":  "BJD_TDB",
        "time_ref":    "exposure_start",
        "date_obs":    str(date_obs) if date_obs else None,
        "exptime_s":   None,
        "barycentric": True,
        "hjd_utc":     None,
    }

    if t is None:
        if date_obs:
            logger.warning("Could not parse DATE-OBS '%s' — using current time", date_obs)
        else:
            logger.debug("DATE-OBS missing — using current time for BJD")
        t = Time.now()
        prov["time_ref"] = "system_clock"
    else:
        # Mid-exposure correction.  Per the FITS convention DATE-OBS marks the
        # start of the exposure; EXPTIME (or EXPOSURE/LIVETIME) is taken as the
        # total integration of the frame, which for a live stack is the
        # accumulated exposure.  Disable via photometry.bjd_midpoint_correction
        # for devices whose DATE-OBS is already the mid- or end-point.
        midpoint = bool(config.get("photometry", {})
                        .get("bjd_midpoint_correction", True))
        exptime = None
        for key in ("EXPTIME", "EXPOSURE", "LIVETIME"):
            try:
                v = float(header.get(key))
                if v > 0:
                    exptime = v
                    break
            except (TypeError, ValueError):
                continue
        prov["exptime_s"] = exptime
        if midpoint and exptime is not None:
            t = t + (exptime / 2.0) * u.s
            prov["time_ref"] = "mid_exposure"

    location = _observer_location(config)

    # HJD_UTC for AAVSO. Computed from the same instant, independently of the
    # barycentric result, so a failure of one does not silently corrupt the
    # other. If this fails the measurement is still good science — it just
    # can't be reported to WebObs without a later conversion.
    try:
        from src.timescales import heliocentric_jd_utc
        prov["hjd_utc"] = round(
            heliocentric_jd_utc(t, ra_deg, dec_deg, location), 6)
    except Exception as exc:
        logger.warning("Heliocentric correction failed (%s) — no HJD recorded", exc)

    try:
        coord = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg)
        ltt = t.light_travel_time(coord, kind="barycentric", location=location)
        return float((t.tdb + ltt).jd), prov
    except Exception as exc:
        logger.warning("Barycentric correction failed (%s) — using JD(TDB) without it", exc)
        prov["barycentric"] = False
        return float(t.tdb.jd), prov


def _observer_location(config: dict) -> EarthLocation:
    """Observer EarthLocation from config, defaulting to the geocenter.

    Prefers observatory lat/lon (filled by geolocation enrichment), then
    safety.observer.  The barycentric Rømer term is dominated by Earth's
    position relative to the barycenter, so the geocenter fallback loses only
    the sub-21 ms observer-on-Earth contribution.
    """
    obs = config.get("observatory", {}) or {}
    lat = obs.get("latitude")
    lon = obs.get("longitude")
    if lat is None or lon is None:
        so = config.get("safety", {}).get("observer", {}) or {}
        lat = so.get("latitude")
        lon = so.get("longitude")
    try:
        lat = float(lat)
        lon = float(lon)
        if lat == 0.0 and lon == 0.0:
            raise ValueError("unset location")
        return EarthLocation(lat=lat * u.deg, lon=lon * u.deg,
                             height=float(obs.get("elevation", 0.0) or 0.0) * u.m)
    except (TypeError, ValueError):
        return EarthLocation.from_geocentric(0.0 * u.m, 0.0 * u.m, 0.0 * u.m)


# ── Helper: crowded-field blend detection ────────────────────────────────────

def _source_has_bright_neighbour(
    data: np.ndarray,
    x: float,
    y: float,
    fwhm_px: float,
    sky_median: float,
    sky_std: float,
    *,
    flux_fraction: float = 0.20,
    separation_fwhm: float = 1.25,
) -> bool:
    """Compatibility boolean wrapper for the diagnostic blend detector."""
    return _bright_neighbour_details(
        data, x, y, fwhm_px, sky_median, sky_std,
        flux_fraction=flux_fraction, separation_fwhm=separation_fwhm,
    ) is not None


def _bright_neighbour_details(
    data: np.ndarray,
    x: float,
    y: float,
    fwhm_px: float,
    sky_median: float,
    sky_std: float,
    *,
    flux_fraction: float = 0.20,
    separation_fwhm: float = 1.25,
) -> dict | None:
    """Return the brightest contaminating peak's pixel and distance."""
    h, w = data.shape
    radius = max(5, int(math.ceil(3.0 * fwhm_px)))
    ix, iy = int(round(x)), int(round(y))
    x0, x1 = max(0, ix - radius), min(w, ix + radius + 1)
    y0, y1 = max(0, iy - radius), min(h, iy + radius + 1)
    stamp = np.asarray(data[y0:y1, x0:x1], dtype=float) - sky_median
    if stamp.size == 0:
        return None

    yy, xx = np.mgrid[y0:y1, x0:x1]
    distance = np.hypot(xx - x, yy - y)
    core_radius = max(2.0, separation_fwhm * fwhm_px)
    core_pixels = stamp[distance <= max(1.0, 0.6 * fwhm_px)]
    finite_core = core_pixels[np.isfinite(core_pixels)]
    if finite_core.size == 0:
        return None
    central = float(np.max(finite_core))
    outer_mask = distance >= core_radius
    outer = stamp[outer_mask]
    if central <= 0 or outer.size == 0:
        return None
    valid_outer = outer_mask & np.isfinite(stamp)
    if not np.any(valid_outer):
        return None
    flat_idx = int(np.argmax(np.where(valid_outer, stamp, -np.inf)))
    ny, nx = np.unravel_index(flat_idx, stamp.shape)
    neighbour = float(stamp[ny, nx])
    if not (neighbour >= max(8.0 * max(sky_std, 1e-6), flux_fraction * central)):
        return None
    neighbour_x, neighbour_y = float(x0 + nx), float(y0 + ny)
    return {
        "x_px": round(neighbour_x, 2),
        "y_px": round(neighbour_y, 2),
        "offset_px": round(float(math.hypot(neighbour_x - x, neighbour_y - y)), 2),
        "peak_adu": round(float(neighbour + sky_median), 1),
    }


# ── Helper: airmass ────────────────────────────────────────────────────────────

def _compute_airmass_ex(header: dict, config: dict) -> tuple:
    """
    Return ``(airmass, provenance)``.  Priority:
      1. AIRMASS keyword in FITS header
      2. Compute from target RA/Dec, DATE-OBS, and observer location in config
      3. Return ``None``.  Unknown geometry must never masquerade as a
         measured value in an AAVSO record.
    """
    am = header.get("AIRMASS")
    if am is not None:
        try:
            return float(am), {"source": "fits_header", "known": True}
        except (TypeError, ValueError):
            pass

    # Explicit None checks: RA=0.0 or Dec=0.0 are valid sky coordinates and
    # must not fall through as "missing" (a plain truthiness test silently
    # dropped airmass for equatorial / RA≈0h targets).
    ra_deg = header.get("RA")
    if ra_deg is None:
        ra_deg = header.get("CRVAL1")
    dec_deg = header.get("DEC")
    if dec_deg is None:
        dec_deg = header.get("CRVAL2")
    date_obs = header.get("DATE-OBS", "")

    if ra_deg is None or dec_deg is None or not date_obs:
        return None, {
            "source": "unknown",
            "known": False,
            "reason": "missing_target_coordinates_or_date_obs",
        }

    obs_cfg = config.get("safety", {}).get("observer", {})
    lat = float(obs_cfg.get("latitude", 0.0))
    lon = float(obs_cfg.get("longitude", 0.0))
    if lat == 0.0 and lon == 0.0:
        logger.debug("Observer lat/lon not configured — airmass unknown")
        return None, {
            "source": "unknown",
            "known": False,
            "reason": "observer_location_not_configured",
        }

    try:
        location = EarthLocation(lat=lat * u.deg, lon=lon * u.deg)
        t        = Time(date_obs, format="isot", scale="utc")
        coord    = SkyCoord(ra=float(ra_deg) * u.deg, dec=float(dec_deg) * u.deg)
        altaz    = coord.transform_to(AltAz(obstime=t, location=location))
        alt_deg  = float(altaz.alt.deg)
        # Kasten & Young (1989) relative air mass — smooth and accurate at
        # low altitude, unlike plain sec(z) (which also had a discontinuous
        # clamp here: alt=5.0° reported 5.76 while alt=5.1° reported ~11).
        # Below 1° altitude the target is unobservable; clamp the formula's
        # input so a below-horizon transform can't produce nonsense.
        h = max(alt_deg, 1.0)
        value = float(1.0 / (math.sin(math.radians(h))
                             + 0.50572 * (h + 6.07995) ** -1.6364))
        return value, {
            "source": "computed_geometry",
            "known": True,
            "altitude_deg": round(alt_deg, 3),
        }
    except Exception as exc:
        logger.warning("Airmass computation failed: %s", exc)
        return None, {
            "source": "unknown",
            "known": False,
            "reason": "geometry_computation_failed",
        }


def _compute_airmass(header: dict, config: dict):
    """Compatibility wrapper returning only the value (which may be ``None``)."""
    return _compute_airmass_ex(header, config)[0]


# ── Patrol check ───────────────────────────────────────────────────────────────

def _run_patrol_check(
    data: np.ndarray,
    wcs,
    bkg_med: float,
    bkg_std: float,
    fwhm_px: float,
    comp_stars: list,
    zero_point: float,
    phot_cfg: dict,
) -> list:
    """
    Scan the image for transient candidates using the calibrated zero_point
    from the main photometry pass.

    Flags two cases:
        new_source  — bright point source not matched in the comparison catalog
        brightening — catalog star significantly brighter than its listed magnitude

    Config keys (under photometry):
        patrol_new_source_mag_limit  (default 14.0)  — faintest new source to flag
        patrol_brightening_delta_mag (default 1.5)   — minimum brightening vs catalog
        patrol_match_radius_arcsec   (default 15.0)  — sky separation for catalog match
    """
    try:
        from photutils.detection import DAOStarFinder
    except ImportError:
        logger.debug("photutils not available — skipping patrol check")
        return []

    try:
        new_src_limit = float(phot_cfg.get("patrol_new_source_mag_limit",  14.0))
        delta_flag    = float(phot_cfg.get("patrol_brightening_delta_mag",  1.5))
        match_radius  = float(phot_cfg.get("patrol_match_radius_arcsec",   15.0))
        thr_deg       = match_radius / 3600.0

        daofind = DAOStarFinder(fwhm=fwhm_px, threshold=5.0 * bkg_std,
                                exclude_border=True)
        sources = daofind(data - bkg_med)
        if sources is None or len(sources) == 0:
            return []

        x_col = "x_centroid" if "x_centroid" in sources.colnames else "xcentroid"
        y_col = "y_centroid" if "y_centroid" in sources.colnames else "ycentroid"

        alerts = []
        for row in sources:
            try:
                px, py = float(row[x_col]), float(row[y_col])
                sky = _pixel_to_skycoord(wcs, px, py)
                if sky is None:
                    continue
                ra, dec = float(sky.ra.deg), float(sky.dec.deg)
            except Exception:
                continue

            peak = float(row["peak"])
            if peak <= 0:
                continue
            est_mag = -2.5 * math.log10(peak) + zero_point

            cos_dec    = math.cos(math.radians(dec))
            matched_cs = None
            for cs in comp_stars:
                if (abs((ra - cs["ra_deg"]) * cos_dec) < thr_deg
                        and abs(dec - cs["dec_deg"]) < thr_deg):
                    matched_cs = cs
                    break

            if matched_cs is None:
                if est_mag <= new_src_limit:
                    alerts.append({
                        "ra_deg":      round(ra, 6),
                        "dec_deg":     round(dec, 6),
                        "est_mag":     round(est_mag, 2),
                        "catalog_mag": None,
                        "delta_mag":   None,
                        "alert_type":  "new_source",
                    })
            else:
                cat_mag = matched_cs.get("mag_v")
                if cat_mag is not None:
                    delta = cat_mag - est_mag   # positive = brighter than catalog
                    if delta >= delta_flag:
                        alerts.append({
                            "ra_deg":      round(ra, 6),
                            "dec_deg":     round(dec, 6),
                            "est_mag":     round(est_mag, 2),
                            "catalog_mag": round(cat_mag, 2),
                            "delta_mag":   round(delta, 2),
                            "alert_type":  "brightening",
                        })

        return alerts

    except Exception as exc:
        logger.warning("Patrol check raised: %s", exc)
        return []


# ── Full-frame survey extraction ("every star in every frame") ────────────────

_CATALOG_CACHE_DIR = os.path.join("data", "catalog_cache")
_CATALOG_CACHE_TTL_DAYS = 30.0


def _wcs_pixel_scale(wcs) -> Optional[float]:
    """Pixel scale in arcsec/px from the WCS CD/CDELT matrix, or None."""
    try:
        cd = wcs.pixel_scale_matrix  # deg/px, works for CD and CDELT forms
        return float(math.sqrt(abs(np.linalg.det(cd))) * 3600.0)
    except Exception:
        return None


def _load_survey_catalog(
    ra_deg: float,
    dec_deg: float,
    radius_deg: float,
    mag_limit: float,
    n_max: int = 600,
) -> list:
    """
    Deep field catalog for full-frame photometry, disk-cached per field center.

    CHORUS revisits the same fields nightly, so a 30-day cache both speeds the
    pipeline and keeps VizieR query volume flat as the survey scales. ATLAS
    REFCAT2 (complete to m≈19) is queried first; Gaia DR3 fills sparse fields.
    Keys are quantized to 0.01° so nightly re-centerings of the same target
    field share one cache entry.
    """
    key = f"{ra_deg:.2f}_{dec_deg:+.2f}_{radius_deg:.2f}_{mag_limit:.1f}".replace(".", "d")
    cache_path = os.path.join(_CATALOG_CACHE_DIR, f"{key}.json")

    try:
        with open(cache_path) as fh:
            cached = json.load(fh)
        age_days = (time.time() - float(cached.get("fetched_at", 0))) / 86400.0
        if age_days < _CATALOG_CACHE_TTL_DAYS and cached.get("stars"):
            logger.debug("Survey catalog cache hit: %s (%d stars, %.1f d old)",
                         key, len(cached["stars"]), age_days)
            return cached["stars"]
    except (OSError, ValueError):
        pass

    stars = _get_comparison_stars_atlas(ra_deg, dec_deg, radius_deg, mag_limit,
                                        n_max=n_max)
    if len(stars) < n_max // 4:
        gaia = _get_comparison_stars_gaia(ra_deg, dec_deg, radius_deg, mag_limit,
                                          n_max=n_max)
        stars = _merge_comp_stars(stars, gaia)
    stars = stars[:n_max]

    if stars:
        try:
            os.makedirs(_CATALOG_CACHE_DIR, exist_ok=True)
            tmp = cache_path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"fetched_at": time.time(), "stars": stars}, fh)
            os.replace(tmp, cache_path)
        except OSError as exc:
            logger.debug("Survey catalog cache write failed: %s", exc)

    logger.info("Survey catalog: %d stars within %.2f° of (%.3f, %+.3f)",
                len(stars), radius_deg, ra_deg, dec_deg)
    return stars


def _record_characterization(wcs, w: int, h: int, fwhm_px: float,
                             survey_sources: list) -> None:
    """Feed this solved frame's measured optics into the rolling
    self-characterization windows (best-effort; never blocks photometry)."""
    try:
        from src import self_characterization
        scale = _wcs_pixel_scale(wcs)
        fov = (scale * math.hypot(w, h) / 3600.0) if scale else None
        limiting = None
        matched = [s["mag"] for s in survey_sources
                   if s.get("matched") and float(s.get("snr") or 0.0) >= 5.0]
        if matched:
            limiting = max(matched)
        self_characterization.record_frame(
            pixel_scale_arcsec=scale,
            fov_deg=fov,
            fwhm_arcsec=(fwhm_px * scale) if scale else None,
            limiting_mag=limiting,
        )
    except Exception as exc:
        logger.debug("Characterization recording skipped: %s", exc)


def _survey_source_key(matched_cs: Optional[dict], ra: float, dec: float) -> str:
    """
    Stable identity for a survey source across nodes and nights.

    Matched sources key on the catalog id when one exists, else on the
    *catalog* position (identical in every query, so identical on every node).
    Unmatched sources key on the measured position quantized to ~3.6″; the
    cloud cone-matches new-source candidates, so bin-edge splits are benign.
    """
    if matched_cs is not None:
        auid = str(matched_cs.get("auid") or "").strip()
        if auid:
            return auid
        return f"c{matched_cs['ra_deg']:.4f}{matched_cs['dec_deg']:+.4f}"
    return f"p{ra:.3f}{dec:+.3f}"


def _run_survey_extraction(
    data: np.ndarray,
    wcs,
    bkg_med: float,
    bkg_std: float,
    fwhm_px: float,
    ap_r: float,
    ann_in: float,
    ann_out: float,
    read_noise: float,
    gain: float,
    catalog_stars: list,
    phot_cfg: dict,
    zero_point: Optional[float] = None,
    zp_scatter: Optional[float] = None,
    bayer_smoothed: bool = False,
) -> tuple:
    """
    Measure every detectable star in the frame with real aperture photometry.

    When ``zero_point`` is None the frame self-calibrates from the matched
    catalog pairs (used by run_survey_pipeline for contributed frames with no
    curated comparison ensemble); otherwise the caller's ensemble zero point
    is used unchanged.

    Returns (sources, zero_point, zp_scatter); sources is [] on failure.
    """
    try:
        from photutils.detection import DAOStarFinder
    except ImportError:
        logger.debug("photutils not available — skipping survey extraction")
        return [], zero_point, zp_scatter

    snr_min     = float(phot_cfg.get("survey_snr_min", 5.0))
    max_sources = int(phot_cfg.get("survey_max_sources", 800))
    match_arcsec = float(phot_cfg.get("survey_match_radius_arcsec", 5.0))
    # Widened from DAOStarFinder's library default (0.2) so a marginally
    # resolved cometary coma isn't rejected before it ever reaches the
    # "extended" heuristic below. This only affects the low tail — genuinely
    # diffuse comae still won't survive DAOStarFinder's point-source model,
    # which is a real limitation of using a stellar finder for coma detection.
    sharplo = float(phot_cfg.get("survey_sharplo", 0.15))

    daofind = DAOStarFinder(fwhm=fwhm_px, threshold=5.0 * bkg_std,
                            exclude_border=True, sharpness_range=(sharplo, 1.0))
    detections = daofind(data - bkg_med)
    if detections is None or len(detections) == 0:
        return [], zero_point, zp_scatter

    x_col = "x_centroid" if "x_centroid" in detections.colnames else "xcentroid"
    y_col = "y_centroid" if "y_centroid" in detections.colnames else "ycentroid"

    detections.sort("peak", reverse=True)
    detections = detections[:max_sources]

    xs = np.asarray(detections[x_col], dtype=float)
    ys = np.asarray(detections[y_col], dtype=float)
    sharpness = np.asarray(detections["sharpness"], dtype=float)
    positions = list(zip(xs, ys))

    fluxes, flux_errors = _aperture_photometry(
        data, positions, ap_r, ann_in, ann_out, read_noise, gain,
        bayer_smoothed=bayer_smoothed)
    if fluxes is None:
        return [], zero_point, zp_scatter

    try:
        ras, decs = wcs.pixel_to_world_values(xs, ys)
        ras = np.asarray(ras, dtype=float)
        decs = np.asarray(decs, dtype=float)
    except Exception as exc:
        logger.warning("Survey WCS conversion failed: %s", exc)
        return [], zero_point, zp_scatter

    # Nearest-catalog-star match, vectorized (≤800 × ≤600 is trivial).
    thr_deg = match_arcsec / 3600.0
    match_idx = np.full(len(ras), -1, dtype=int)
    if catalog_stars:
        cat_ra  = np.array([c["ra_deg"] for c in catalog_stars])
        cat_dec = np.array([c["dec_deg"] for c in catalog_stars])
        cos_dec = np.cos(np.radians(decs))[:, None]
        d2 = ((ras[:, None] - cat_ra[None, :]) * cos_dec) ** 2 \
             + (decs[:, None] - cat_dec[None, :]) ** 2
        nearest = np.argmin(d2, axis=1)
        near_d2 = d2[np.arange(len(ras)), nearest]
        match_idx = np.where(near_d2 <= thr_deg ** 2, nearest, -1)

    valid = fluxes > 0
    instr = np.full(len(fluxes), np.nan)
    instr[valid] = -2.5 * np.log10(np.maximum(fluxes[valid], 1e-10))

    # Self-calibrate the zero point from matched pairs when none was supplied.
    if zero_point is None:
        zps, zpw = [], []
        for i in range(len(ras)):
            ci = int(match_idx[i])
            if ci < 0 or not valid[i]:
                continue
            cs = catalog_stars[ci]
            ref = cs.get("mag_v")
            if ref is None:
                continue
            sigma_instr = 1.0857 * (flux_errors[i] / fluxes[i]) if flux_errors[i] > 0 else 0.05
            cat_err = float(cs.get("mag_err") or 0.05)
            sigma_zp = math.sqrt(sigma_instr ** 2 + cat_err ** 2)
            zps.append(ref - instr[i])
            zpw.append(1.0 / max(sigma_zp ** 2, 1e-6))
        if len(zps) < 5:
            logger.warning("Survey self-calibration failed: only %d matched "
                           "catalog stars", len(zps))
            return [], None, None
        zp_arr, w_arr = np.array(zps), np.array(zpw)
        from astropy.stats import sigma_clip as _sigma_clip
        masked = _sigma_clip(zp_arr, sigma=2.5, maxiters=5)
        good = ~masked.mask
        zp_arr, w_arr = zp_arr[good], w_arr[good]
        zero_point = float(np.average(zp_arr, weights=w_arr))
        zp_scatter = float(np.std(zp_arr)) if len(zp_arr) > 1 else 0.05
        logger.info("Survey self-calibrated ZP=%.3f scatter=%.3f from %d stars",
                    zero_point, zp_scatter, len(zp_arr))

    zp_err = float(zp_scatter or 0.05)

    # Frame-local "what does a star look like" baseline for the extended-
    # source (comet coma) heuristic below: median DAOStarFinder sharpness of
    # the catalog-matched (known-stellar) sources in this same frame, so the
    # comparison self-calibrates to this image's seeing/PSF rather than a
    # fixed constant.
    stellar_mask = (match_idx >= 0) & valid
    stellar_sharp_med = (float(np.median(sharpness[stellar_mask]))
                        if np.any(stellar_mask) else None)
    sharp_drop = float(phot_cfg.get("survey_comet_sharpness_drop", 0.15))

    sources = []
    for i in range(len(ras)):
        if not valid[i] or flux_errors[i] <= 0:
            continue
        snr = float(fluxes[i] / flux_errors[i])
        if snr < snr_min:
            continue
        mag = float(instr[i] + zero_point)
        sigma_poisson = 1.0857 * (flux_errors[i] / fluxes[i])
        mag_err = float(math.sqrt(sigma_poisson ** 2 + zp_err ** 2))
        ci = int(match_idx[i])
        cs = catalog_stars[ci] if ci >= 0 else None
        src_sharp = float(sharpness[i])
        extended = bool(stellar_sharp_med is not None
                       and src_sharp <= stellar_sharp_med - sharp_drop)
        sources.append({
            "key":     _survey_source_key(cs, float(ras[i]), float(decs[i])),
            "ra":      round(float(ras[i]), 5),
            "dec":     round(float(decs[i]), 5),
            "mag":     round(mag, 3),
            "mag_err": round(mag_err, 3),
            "snr":     round(snr, 1),
            "cat_mag": round(float(cs["mag_v"]), 3) if cs and cs.get("mag_v") is not None else None,
            "cat_err": round(float(cs.get("mag_err") or 0.05), 3) if cs else None,
            "cat_src": cs.get("source", "") if cs else "",
            "catalog_band": (cs.get("mag_band") or cs.get("band") or "V") if cs else "",
            "matched": cs is not None,
            "instrumental_mag": round(float(instr[i]), 5),
            "instrumental_err": round(float(sigma_poisson), 5),
            "catalog_color": (round(float(cs["color"]), 4)
                              if cs and cs.get("color") is not None else None),
            "catalog_color_band": cs.get("color_band", "") if cs else "",
            "flags": (["extended"] if extended else [])
                     + (["unmatched"] if cs is None else []),
            "sharpness": round(src_sharp, 3),
            "extended": extended,
        })

    logger.info("Survey extraction: %d sources (%d catalog-matched) at SNR≥%.0f",
                len(sources), sum(1 for s in sources if s["matched"]), snr_min)
    return sources, zero_point, zp_scatter


def run_survey_pipeline(fits_path: str, config: dict) -> Optional[dict]:
    """
    Target-less full-frame photometry for contributed frames.

    Unlike run_pipeline, no OBJECT/RA/DEC is required: the frame anchors on its
    own WCS center, the zero point self-calibrates from catalog-matched field
    stars, and every detectable star is measured. Frames must either carry a
    WCS already or have RA/DEC pointing headers a local solver can start from.
    """
    t0 = time.monotonic()
    try:
        from src.telescope_specs import enrich_config_with_telescope
        config = enrich_config_with_telescope(config)
    except Exception as exc:
        logger.debug("Telescope enrichment skipped: %s", exc)
    phot_cfg = config.get("photometry", {})
    node_id = phot_cfg.get("node_id", "node_unknown")
    filter_name = phot_cfg.get("filter_name", "CV")

    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            header = dict(hdul[0].header)
            data = np.array(hdul[0].data, dtype=np.float32)
    except Exception as exc:
        logger.error("Cannot open FITS %s: %s", fits_path, exc)
        return None
    if data is None or data.size == 0:
        logger.error("FITS file has no image data: %s", fits_path)
        return None
    if data.ndim == 3:
        caxis = int(np.argmin(data.shape))
        data = data.mean(axis=caxis)
    if data.ndim != 2:
        logger.error("Unexpected data shape %s in %s", data.shape, fits_path)
        return None
    bayer_smoothed = False
    if header.get("BAYERPAT"):
        from src.telescope_specs import bayer_luminance
        data = bayer_luminance(data, header.get("SATURATE"))
        bayer_smoothed = True

    image_type = str(header.get("IMAGETYP", "LIGHT")).strip().upper()
    if image_type not in ("LIGHT", "LIGHT FRAME", ""):
        logger.info("Skipping non-LIGHT frame (IMAGETYP=%s): %s",
                    image_type, os.path.basename(fits_path))
        return None

    hdr_gain = header.get("EGAIN") or header.get("CCDGAIN")
    gain = float(hdr_gain) if hdr_gain is not None else float(phot_cfg.get("gain", 1.0))

    # WCS: use one already present, else solve from the pointing headers.
    hint_ra  = header.get("RA")
    hint_dec = header.get("DEC")
    has_wcs = _header_has_celestial_wcs(header)
    if not has_wcs:
        if hint_ra is None or hint_dec is None:
            logger.warning("Frame has no WCS and no RA/DEC pointing headers — "
                           "cannot survey %s", os.path.basename(fits_path))
            return None
        if not _ensure_wcs(
            fits_path, float(hint_ra), float(hint_dec),
            solver=str(phot_cfg.get("solver", "astap")).strip().lower(),
            astap_path=phot_cfg.get("astap_path", "astap"),
            solve_field_path=phot_cfg.get("solve_field_path", "solve-field"),
            search_radius=float(phot_cfg.get("astap_search_radius", 10)),
            pixel_scale=phot_cfg.get("pixel_scale"),
        ):
            logger.error("Plate solve failed — cannot survey without WCS")
            return None

    try:
        with fits.open(fits_path, memmap=False, ignore_missing_simple=True) as hdul:
            header = dict(hdul[0].header)
            wcs = _wcs_from_header(hdul[0].header)
    except Exception as exc:
        logger.error("Cannot load WCS from %s: %s", fits_path, exc)
        return None
    if wcs is None:
        logger.error("Cannot load celestial WCS from %s", fits_path)
        return None

    h, w = data.shape
    try:
        center_ra, center_dec = (float(v) for v in
                                 wcs.pixel_to_world_values(w / 2.0, h / 2.0))
    except Exception as exc:
        logger.error("Cannot derive frame center from WCS: %s", exc)
        return None

    # Contributed frames come from multi-band rigs: the frame's own FILTER
    # header outranks the node-level default.
    hdr_filter = str(header.get("FILTER") or "").strip()
    if hdr_filter:
        from src.calibration_identity import resolve_band
        _resolved = resolve_band(phot_cfg, hdr_filter)
        if _resolved is None:
            from src.calibration_identity import unsupported_filter_message
            msg = unsupported_filter_message(phot_cfg, hdr_filter)
            logger.error("%s: %s", os.path.basename(fits_path), msg)
            return None
        filter_name = _resolved[0][:8]

    fwhm_px = _estimate_fwhm(data, fallback_px=float(phot_cfg.get("fwhm_fallback_px", 4.0)))
    from astropy.stats import sigma_clipped_stats as _scs
    _, bkg_med, bkg_std = _scs(data, sigma=3.0)

    ap_factor   = float(phot_cfg.get("aperture_factor",  2.5))
    ann_inner_f = float(phot_cfg.get("annulus_inner",    4.0))
    ann_outer_f = float(phot_cfg.get("annulus_outer",    6.0))
    ap_r    = max(3.0, fwhm_px * ap_factor)
    ann_in  = max(ap_r + 1.0, fwhm_px * ann_inner_f)
    ann_out = max(ann_in + 3.0, fwhm_px * ann_outer_f)
    read_noise = float(phot_cfg.get("read_noise", header.get("RDNOISE", 5.0)))

    scale = _wcs_pixel_scale(wcs) or float(phot_cfg.get("pixel_scale", 2.4))
    half_diag_deg = 0.5 * math.hypot(w, h) * scale / 3600.0
    survey_mag_limit = float(phot_cfg.get("survey_mag_limit",
                                          float(phot_cfg.get("mag_limit") or 15.0) + 2.0))
    catalog_stars = _load_survey_catalog(
        center_ra, center_dec, half_diag_deg, survey_mag_limit,
        n_max=int(phot_cfg.get("survey_catalog_max", 600)))
    if not catalog_stars:
        logger.error("No survey catalog stars for field (%.3f, %+.3f)",
                     center_ra, center_dec)
        return None

    sources, zero_point, zp_scatter = _run_survey_extraction(
        data, wcs, bkg_med, bkg_std, fwhm_px,
        ap_r, ann_in, ann_out, read_noise, gain,
        catalog_stars, phot_cfg, bayer_smoothed=bayer_smoothed)
    if not sources or zero_point is None:
        return None

    max_zp_scatter = float(phot_cfg.get("survey_max_zp_scatter", 0.15))
    if zp_scatter is not None and zp_scatter > max_zp_scatter:
        logger.warning("Survey frame rejected: zp_scatter %.3f > %.3f",
                       zp_scatter, max_zp_scatter)
        return None

    bjd, time_provenance = _compute_bjd_ex(header, center_ra, center_dec, config)
    airmass = _compute_airmass(header, config)

    _record_characterization(wcs, w, h, fwhm_px, sources)

    elapsed = time.monotonic() - t0
    logger.info("Survey pipeline done in %.1f s — %d sources, ZP=%.3f±%.3f, "
                "file=%s", elapsed, len(sources), zero_point, zp_scatter,
                os.path.basename(fits_path))

    return {
        "kind":            "survey",
        "node_id":         node_id,
        "bjd":             round(bjd, 6),
        "filter":          filter_name,
        "physical_filter": hdr_filter or None,
        "center_ra":       round(center_ra, 5),
        "center_dec":      round(center_dec, 5),
        "zero_point":      round(zero_point, 3),
        "zp_scatter":      round(zp_scatter, 3) if zp_scatter is not None else None,
        "fwhm":            round(fwhm_px, 2),
        "airmass":         round(airmass, 3) if airmass is not None else None,
        "n_sources":       len(sources),
        "fits_file":       os.path.basename(fits_path),
        "survey_sources":  sources,
        "date_obs":        str(header.get("DATE-OBS", "") or ""),
        "timestamp_trusted": time_provenance.get("time_ref") != "system_clock",
        "time_provenance": time_provenance,
        "item_id":         str(header.get("BSITEM", "") or ""),
        "bundle_id":       str(header.get("BSBUNDLE", "") or ""),
    }
