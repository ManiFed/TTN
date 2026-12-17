#!/usr/bin/env python3
"""
AAVSO submission module — The Telescope Net Node v1.

Takes a measurement dict from photometry.run_pipeline(), formats it into
AAVSO Extended File Format, uploads it to AAVSO WebObs 2.0, and writes a
full audit trail to disk.

Public API
----------
    from aavso_submission import submit, preflight
    result = submit(measurement, config)   # returns dict
    ready  = preflight(config)             # gate research nights early

Result dict
-----------
    {
        "status":        "accepted" | "rejected" | "skipped" | "dry_run" | "error",
        "accepted":      int,
        "rejected":      int,
        "file_path":     str | None,
        "response_path": str | None,
        "record_path":   str | None,
        "message":       str,
    }

Config keys (config["aavso"])
------------------------------
    observer_code:         AAVSO observer code (OBSCODE), e.g. "MXYZ"  [required]
    username:              AAVSO website login username       [required to POST without a cookie]
    password:              AAVSO website login password       [required to POST without a cookie]
    audit_dir:             local directory for audit trail (default: "aavso_submissions")
    dry_run:               if true, format and save but do not POST (default: false)
    submit_poor_quality:   if true, submit even when quality_flag=="poor" (default: false)
    chart_id:              VSP chart ID to include in submission (default: "na")
    submit_url:            submission page override (default: WebObs 2.0)
    session_cookie:        cookie string from a browser signed in to AAVSO,
                           used instead of username/password when set
    auto_confirm:          confirm the WebObs 2.0 preview page (default: true)
"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src import aavso_webobs
from src.shared_models import expand_env, is_exoplanet_name

logger = logging.getLogger("aavso_submission")

_WEBOBS_URL  = aavso_webobs.SUBMIT_URL
_SOFTWARE_ID = "The Telescope Net Node v1"


# ── Preflight (gate research nights before they burn clear sky) ────────────────

def preflight(config: dict, *, cloud_connected: bool = False) -> dict:
    """
    Whether AAVSO submission is configured for a real research night.

    Call this *before* accepting a research programme or starting a photometry
    schedule. ``submit()`` still dry-runs / skips at POST time; this refuses
    earlier so a non-technical owner is not surprised at dawn.

    Problems are named after the config keys so the owner knows what to set:
    ``aavso.dry_run: true``, ``aavso.observer_code``, ``aavso.username``/``password``.

    Sign-in is required only when this node would POST to WebObs
    (``aavso.submit_from_node``, defaulting to True when the cloud is off), and
    a browser cookie (``aavso.session_cookie``) is as good as a username and
    password: the WebObs 2.0 route the network uses is cookie-only.
    ``dry_run`` and ``observer_code`` are always required for AAVSO-aimed runs.

    ``cloud_connected`` is whether this process still has a live cloud link.
    Turning ``cloud.enabled`` off in config.yaml takes effect at restart, so
    a node can have it off in the file and still be uploading.
    """
    aavso_cfg = config.get("aavso") or {}
    if not isinstance(aavso_cfg, dict):
        aavso_cfg = {}

    observer_code = str(aavso_cfg.get("observer_code") or "").strip()
    username = str(expand_env(aavso_cfg.get("username", "")) or "").strip()
    password = str(expand_env(aavso_cfg.get("password", "")) or "").strip()
    session_cookie = str(expand_env(aavso_cfg.get("session_cookie", "")) or "").strip()
    signed_in = bool((username and password) or session_cookie)
    dry_run = bool(aavso_cfg.get("dry_run", False))
    cloud_enabled = bool((config.get("cloud") or {}).get("enabled", False))
    submit_from_node = bool(aavso_cfg.get("submit_from_node", not cloud_enabled))

    # A rehearsal (the simulator rig sets it) runs schedules on purpose with
    # dry_run on, so the night flow can be tested end to end; every file is
    # saved locally and nothing is posted. Only together with dry_run, so it
    # can never make a real night submit, and only with the cloud off: the
    # node's dry_run doesn't reach the cloud's upload and batch path, so a
    # cloud-connected rehearsal could put its measurements in a live batch.
    # The live link counts too: switching the cloud off in config.yaml
    # leaves a running cloud link uploading until NodeAgent restarts.
    rehearsal_asked = bool(aavso_cfg.get("rehearsal", False)) and dry_run
    rehearsal = rehearsal_asked and not cloud_enabled and not cloud_connected

    # When the cloud submits, the node's own dry_run and observer_code never
    # reach AAVSO, so they must not hold up the night. A fresh install ships
    # with both unset and was refusing every cloud plan.
    cloud_submits = ((cloud_enabled or cloud_connected) and not submit_from_node
                     and not rehearsal_asked)

    problems: list[str] = []
    if dry_run and not rehearsal and not cloud_submits:
        if rehearsal_asked and cloud_enabled:
            problems.append("cloud.enabled: true (a rehearsal needs the cloud off)")
        elif rehearsal_asked:
            problems.append("cloud still connected (restart NodeAgent)")
        else:
            problems.append("aavso.dry_run: true")
    if not observer_code and not cloud_submits:
        problems.append("aavso.observer_code")
    if submit_from_node and not signed_in:
        problems.append("aavso.username/password")

    if rehearsal_asked:
        # Never tell a rehearsal to turn dry_run off, whether or not the cloud
        # is on: with credentials set, that would make its next run a live
        # submission.
        how = (
            "For a rehearsal, keep aavso.dry_run: true and cloud.enabled: false, "
            "set aavso.observer_code, and restart NodeAgent if the cloud was "
            "on — then accept or start again."
        )
    else:
        how = (
            "Set aavso.observer_code to your AAVSO OBSCODE, set aavso.username and "
            "aavso.password (or export AAVSO_USERNAME / AAVSO_PASSWORD) or export "
            "AAVSO_SESSION_COOKIE from a signed-in browser, and set "
            "aavso.dry_run: false in config.yaml — then accept or start again."
        )
    if problems:
        named = "; ".join(problems)
        message = f"AAVSO research blocked — {named}. {how}"
    elif cloud_submits:
        message = "Ready. The network submits this node's observations to AAVSO."
    elif rehearsal:
        message = ("AAVSO rehearsal: schedules run, files are saved locally "
                   "and nothing is sent to AAVSO (aavso.rehearsal with dry_run, cloud off).")
    else:
        message = "AAVSO submission ready."

    return {
        "ok": not problems,
        "dry_run": dry_run,
        "rehearsal": rehearsal,
        "observer_code_set": bool(observer_code),
        "credentials_set": signed_in,
        "session_cookie_set": bool(session_cookie),
        "submit_from_node": submit_from_node,
        "problems": problems,
        "message": message,
    }


# ── Public entry point ─────────────────────────────────────────────────────────

def submit(measurement: dict, config: dict) -> dict:
    """
    Format measurement as AAVSO Extended File Format, POST to WebObs, record locally.

    Never raises — returns a result dict with status="error" on failure so the
    caller can continue processing additional observations.
    """
    aavso_cfg     = config.get("aavso", {})
    observer_code = aavso_cfg.get("observer_code", "").upper().strip()
    username      = expand_env(aavso_cfg.get("username", ""))
    password      = expand_env(aavso_cfg.get("password", ""))
    session_cookie = str(expand_env(aavso_cfg.get("session_cookie", "")) or "").strip()
    audit_dir     = Path(aavso_cfg.get("audit_dir", "aavso_submissions"))
    dry_run       = bool(aavso_cfg.get("dry_run", False))
    submit_poor   = bool(aavso_cfg.get("submit_poor_quality", False))
    submit_url    = aavso_cfg.get("submit_url", _WEBOBS_URL)

    # When the cloud is enabled it owns AAVSO submission (one network batch under
    # a single OBSCODE), so the node must not also POST — that would send every
    # observation to WebObs twice.  The node still formats and saves the file for
    # the local audit trail and uploads it to the cloud.  submit_from_node
    # defaults to True only for a standalone node with no cloud.
    cloud_enabled    = bool(config.get("cloud", {}).get("enabled", False))
    submit_from_node = bool(aavso_cfg.get("submit_from_node", not cloud_enabled))

    if is_exoplanet_name(measurement.get("target_name", "")):
        return {
            "status":        "skipped",
            "accepted":      0,
            "rejected":      0,
            "file_path":     None,
            "response_path": None,
            "record_path":   None,
            "message":       "exoplanet transit data is not variable-star photometry, "
                             "submission skipped",
        }

    if not observer_code:
        logger.error("aavso.observer_code not set in config — cannot submit")
        return _error_result("observer_code not configured")

    quality = measurement.get("quality_flag", "poor")
    if quality == "poor" and not submit_poor:
        logger.info(
            "Skipping submission: quality=poor "
            "(set aavso.submit_poor_quality: true to override)"
        )
        return {
            "status":        "skipped",
            "accepted":      0,
            "rejected":      0,
            "file_path":     None,
            "response_path": None,
            "record_path":   None,
            "message":       "quality=poor, submission skipped",
        }

    try:
        submission_text = _format_extended(measurement, observer_code, aavso_cfg)
    except ValueError as exc:
        logger.error("Cannot format submission: %s", exc)
        return _error_result(str(exc))

    # ── Determine audit file paths ─────────────────────────────────────────────
    target_slug = re.sub(r"[^A-Za-z0-9_-]", "_", measurement.get("target_name", "unknown"))
    bjd_str     = f"{measurement.get('bjd', 0.0):.6f}"
    stem        = f"{target_slug}_{bjd_str}"
    date_dir    = audit_dir / datetime.now(timezone.utc).strftime("%Y-%m-%d")

    try:
        date_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create audit directory %s: %s", date_dir, exc)
        return _error_result(f"audit directory error: {exc}")

    file_path     = date_dir / f"{stem}.txt"
    response_path = date_dir / f"{stem}_response.txt"
    record_path   = date_dir / f"{stem}_record.json"

    try:
        file_path.write_text(submission_text, encoding="utf-8")
    except OSError as exc:
        logger.error("Cannot write submission file %s: %s", file_path, exc)
        return _error_result(f"file write error: {exc}")

    logger.info("Submission file saved: %s", file_path)

    # ── POST or skip ───────────────────────────────────────────────────────────
    if dry_run:
        logger.info("Dry run — skipping POST to WebObs")
        result = _make_result("dry_run", 0, 0, str(file_path), None, "dry_run: file saved, no POST")

    elif not submit_from_node:
        logger.info("Cloud owns AAVSO submission — node saved audit file only, no POST")
        result = _make_result("audit", 0, 0, str(file_path), None,
                              "cloud owns submission; node saved audit file only")

    elif (not username or not password) and not session_cookie:
        logger.warning("aavso.username/password and aavso.session_cookie not configured "
                       "— file saved but not submitted")
        result = _make_result("skipped", 0, 0, str(file_path), None, "credentials not configured")

    else:
        result = _post_to_webobs(
            submission_text, username, password, submit_url,
            str(file_path), str(response_path), aavso_cfg,
        )

    # ── Write audit record ─────────────────────────────────────────────────────
    record = {
        "submitted_at":  datetime.now(timezone.utc).isoformat(),
        "measurement":   measurement,
        "observer_code": observer_code,
        "dry_run":       dry_run,
        "status":        result["status"],
        "accepted":      result["accepted"],
        "rejected":      result["rejected"],
        "message":       result["message"],
        "file_path":     result["file_path"],
        "response_path": result.get("response_path"),
    }
    try:
        record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        result["record_path"] = str(record_path)
    except OSError as exc:
        logger.warning("Could not write audit record %s: %s", record_path, exc)
        result["record_path"] = None

    logger.info(
        "Submission complete — status=%s accepted=%d rejected=%d",
        result["status"], result["accepted"], result["rejected"],
    )
    return result


# ── AAVSO Extended File Format ─────────────────────────────────────────────────

def aavso_date(measurement: dict) -> float:
    """The HJD_UTC to write in the DATE column.

    The pipeline works in BJD_TDB, which the Extended Format does not accept
    (#DATE= takes JD, HJD or EXCEL). Measurements carry `hjd` computed at
    photometry time; older ones are converted from their BJD using the target
    coordinates. Both differ from the BJD by about 68 seconds, so there is no
    honest way to emit the BJD under an HJD header.

    Raises ValueError when neither is possible — the caller must skip the
    observation rather than submit a timestamp that is a minute wrong.
    """
    hjd = measurement.get("hjd")
    if hjd:
        return float(hjd)

    bjd = measurement.get("bjd") or 0.0
    ra, dec = measurement.get("ra_deg"), measurement.get("dec_deg")
    if bjd and ra is not None and dec is not None:
        from src.timescales import hjd_utc_from_bjd_tdb
        return hjd_utc_from_bjd_tdb(float(bjd), float(ra), float(dec))

    raise ValueError(
        "measurement has no HJD and cannot be converted (missing target "
        "coordinates) — refusing to report a BJD as an HJD")


def _format_extended(measurement: dict, observer_code: str, aavso_cfg: dict) -> str:
    """
    Build an AAVSO Extended File Format document for a single observation.

    Spec: https://www.aavso.org/aavso-extended-file-format

    Column order: NAME,DATE,MAG,MERR,FILT,TRANS,MTYPE,CNAME,CMAG,KNAME,KMAG,AMASS,GROUP,CHART,NOTES

    Raises ValueError if the measurement carries no HJD — see aavso_date().
    """
    filter_name = measurement.get("filter", "CV")
    chart_id    = aavso_cfg.get("chart_id", "na") or "na"

    header = "\n".join([
        "#TYPE=Extended",
        f"#OBSCODE={observer_code}",
        f"#SOFTWARE={_SOFTWARE_ID}",
        "#DELIM=,",
        "#DATE=HJD",
        "#OBSTYPE=CCD",
        "#NAME,DATE,MAG,MERR,FILT,TRANS,MTYPE,CNAME,CMAG,KNAME,KMAG,AMASS,GROUP,CHART,NOTES",
    ])

    # Target name must not contain commas — replace with space if present
    name = measurement.get("target_name", "UNKNOWN").replace(",", " ")
    date = f"{aavso_date(measurement):.6f}"
    mag  = f"{measurement.get('magnitude', 99.999):.3f}"
    merr = f"{measurement.get('uncertainty', 9.999):.3f}"

    airmass_val = measurement.get("airmass")
    amass = f"{airmass_val:.2f}" if airmass_val is not None else "na"

    # Ensemble differential photometry — no single comparison star to name
    cname = "ENSEMBLE"
    cmag  = "na"
    kname = "na"
    kmag  = "na"

    notes = "|".join([
        f"fwhm={measurement.get('fwhm', 'na')}",
        f"snr={measurement.get('snr', 'na')}",
        f"comp={measurement.get('comparison_stars', 'na')}",
        f"zp_scatter={measurement.get('zp_scatter', 'na')}",
        f"node={measurement.get('node_id', 'na')}",
        f"quality={measurement.get('quality_flag', 'na')}",
        f"fits={measurement.get('fits_file', 'na')}",
        # The DATE column is HJD_UTC because that is what the format accepts;
        # the full-precision barycentric timestamp travels alongside it so the
        # archived observation is never the lossy version.
        f"bjd_tdb={measurement.get('bjd', 0.0):.6f}",
    ])

    row = ",".join([
        name, date, mag, merr,
        filter_name,
        "NO",        # TRANS: not transformed to standard system
        "DIFF",      # MTYPE: differential photometry
        cname, cmag,
        kname, kmag,
        amass,
        "na",        # GROUP
        chart_id,
        notes,
    ])

    return header + "\n" + row + "\n"


# ── WebObs 2.0 upload ─────────────────────────────────────────────────────────

def _post_to_webobs(
    submission_text: str,
    username: str,
    password: str,
    url: str,
    file_path: str,
    response_path: str,
    aavso_cfg: Optional[dict] = None,
) -> dict:
    """Upload one observation through WebObs 2.0 and return a result dict.

    WebObs 1.0's form endpoint is retired, so the transport lives in
    ``aavso_webobs``: it signs in, finds the submission page's upload form and
    posts the file through it, then confirms the preview page.  The raw response
    is still written beside the submission for the audit trail.
    """
    cfg = dict(aavso_cfg or {})
    cfg.setdefault("username", username)
    cfg.setdefault("password", password)
    if url:
        cfg.setdefault("submit_url", url)

    filename = Path(file_path).name if file_path else "observation.txt"
    result = aavso_webobs.submit(submission_text, filename, cfg)
    response_text = result.response_text or ""

    # Always leave an auditable trail in logs (issue #87), not only on disk.
    logger.info(
        "WebObs HTTP %s content-type=%s body=%.500s",
        result.http_status, result.content_type or "-",
        response_text.replace("\n", " ")[:500],
    )

    if not response_text:
        return _make_result(result.status, result.accepted, result.rejected,
                            file_path, None, result.message)

    # Save raw response regardless of status
    try:
        Path(response_path).write_text(response_text, encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not save response file: %s", exc)
        response_path = None

    return _make_result(result.status, result.accepted, result.rejected,
                        file_path, response_path, result.message)


# ── Result helpers ─────────────────────────────────────────────────────────────

def _make_result(
    status: str,
    accepted: int,
    rejected: int,
    file_path: Optional[str],
    response_path: Optional[str],
    message: str,
) -> dict:
    return {
        "status":        status,
        "accepted":      accepted,
        "rejected":      rejected,
        "file_path":     file_path,
        "response_path": response_path,
        "record_path":   None,   # filled in by submit() after writing
        "message":       message,
    }


def _error_result(message: str) -> dict:
    return _make_result("error", 0, 0, None, None, message)
