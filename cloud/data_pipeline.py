#!/usr/bin/env python3
"""
Data pipeline — everything that happens after a node uploads a measurement.

    ingest_measurement()   — validate, store with capture-time conditions
    cross_validate()       — compare co-temporal measurements across nodes
    light_curve()          — aggregated light curve per target
    submit_pending_batch() — AAVSO Extended Format batch under the network
                             observer code, POSTed to WebObs
    store_raw_image() / prune_raw_images() — short-term FITS retention

Quality policy: only 'good'/'acceptable' measurements that cross-validation
did not flag as outliers go to AAVSO.  Single-node measurements (nothing to
compare against) are submitted after a configurable hold-back window.
"""

import json
import logging
import math
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import psycopg2.errors
from werkzeug.utils import secure_filename

from cloud import db, incidents, ops_alerts
from src import aavso_webobs
from src.shared_models import EXOPLANET_NAME_PATTERN
from src.shared_models import Measurement

logger = logging.getLogger("cloud.data_pipeline")

_WEBOBS_URL = aavso_webobs.SUBMIT_URL
_SOFTWARE_ID = "The Telescope Net Cloud v1"

# Two measurements are "co-temporal" for cross-validation within this window
XVAL_WINDOW_DAYS = 0.03           # ≈ 43 minutes
XVAL_OUTLIER_MAG = 0.30           # flag if > this from the co-temporal median
                                  # and > 3× combined uncertainty


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Ingest ─────────────────────────────────────────────────────────────────────

def ingest_measurement(node_id: str, payload: dict,
                       conditions: Optional[dict] = None) -> dict:
    """
    Validate and store one uploaded measurement.
    Returns {"ok": True, "id": ...} or {"ok": False, "error": ...}.
    Duplicate uploads (same node/target/bjd/filter) are acknowledged idempotently.
    """
    m = Measurement.from_dict(payload)
    m.node_id = node_id
    if not m.is_valid():
        logger.warning(
            "Measurement refused from %s: target=%r bjd=%r mag=%r unc=%r quality=%r",
            node_id, m.target_name, m.bjd, m.magnitude, m.uncertainty,
            m.quality_flag)
        incidents.log(
            node_id,
            "measurement_validation_failed",
            severity="warning",
            target_name=m.target_name,
            detail={"reason": "bounds", "payload": payload},
        )
        return {"ok": False, "rejected": True,
                "error": "measurement failed validation bounds"}

    try:
        row_id = db.execute(
            """INSERT INTO measurements
                   (node_id, target_name, bjd, hjd, magnitude, uncertainty, filter,
                    airmass, fwhm, snr, comparison_stars, quality_flag,
                    zero_point, zp_scatter, fits_file, sky_mag, conditions, received_at,
                    item_id, bundle_id, response_fingerprint, instrumental_magnitude)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (m.node_id, m.target_name, m.bjd, m.hjd, m.magnitude, m.uncertainty,
             m.filter, m.airmass, m.fwhm, m.snr, m.comparison_stars,
             m.quality_flag, m.zero_point, m.zp_scatter, m.fits_file,
             m.sky_mag, json.dumps(conditions or {}), _now(), m.item_id,
             m.bundle_id, m.response_fingerprint, m.instrumental_magnitude),
            returning_id=True,
        )
    except Exception as exc:
        if isinstance(exc, psycopg2.errors.UniqueViolation):
            logger.info("Duplicate measurement ignored: %s %s bjd=%.5f",
                        node_id, m.target_name, m.bjd)
            return {"ok": True, "id": None, "duplicate": True}
        logger.error("Measurement insert failed: %s", exc)
        incidents.log(
            node_id,
            "measurement_storage_failed",
            severity="error",
            target_name=m.target_name,
            detail={"error": str(exc)},
        )
        # Bad values will fail every time; anything else (database restarting,
        # connection lost) is worth the node's retry.
        refused = isinstance(exc, (psycopg2.DataError, psycopg2.IntegrityError,
                                   ValueError))
        return {"ok": False, "error": "storage error",
                **({"rejected": True} if refused else {"retry": True})}

    logger.info("Measurement stored: %s %s mag=%.3f±%.3f quality=%s",
                node_id, m.target_name, m.magnitude, m.uncertainty, m.quality_flag)

    patrol_alerts = (payload or {}).get("patrol_alerts") or []
    if patrol_alerts and row_id:
        store_patrol_alerts(row_id, node_id, m.target_name, m.bjd, patrol_alerts)

    if m.quality_flag == "poor" or m.uncertainty > 0.3 or m.comparison_stars < 3:
        incidents.log(
            node_id,
            "borderline_photometry",
            severity="warning",
            target_name=m.target_name,
            measurement_id=row_id,
            detail={
                "quality_flag": m.quality_flag,
                "uncertainty": m.uncertainty,
                "comparison_stars": m.comparison_stars,
                "snr": m.snr,
            },
        )
    cross_validate(m.target_name, m.bjd, m.filter)
    if row_id and m.response_fingerprint:
        try:
            from cloud import calibration
            calibration.apply_to_measurement(row_id, payload, _active_config())
        except Exception as exc:
            logger.warning("Network calibration skipped for measurement %s: %s",
                           row_id, exc)
    if m.quality_flag in ("good", "acceptable") and row_id:
        _maybe_create_highlights(row_id, node_id, m)
    return {"ok": True, "id": row_id}


def _active_config() -> dict:
    """Read the Flask app config lazily without creating an import cycle."""
    try:
        from cloud import server
        return getattr(server, "_config", {}) or {}
    except Exception:
        return {}


_HIGHLIGHT_HEADLINES = {
    "SN":       "Your telescope caught a supernova!",
    "TDE":      "Your telescope observed a tidal disruption event!",
    "GRB":      "Your telescope captured a gamma-ray burst!",
    "NOVA":     "Your telescope detected a stellar nova outburst!",
    "CV":       "Your telescope caught a cataclysmic variable in outburst!",
    "EXOPLANET":"Your telescope observed a planetary transit!",
}


def _maybe_create_highlights(measurement_id: int, node_id: str,
                              m: "Measurement") -> None:
    """Create member_highlights records when a time_critical target is observed."""
    target = db.query_one(
        "SELECT target_type, time_critical FROM targets WHERE name = %s",
        (m.target_name,),
    )
    if not target or not target.get("time_critical"):
        return

    owners = db.query(
        "SELECT user_id FROM node_members WHERE node_id = %s", (node_id,)
    )
    if not owners:
        return

    ttype   = (target.get("target_type") or "unknown").upper()
    headline = _HIGHLIGHT_HEADLINES.get(ttype, "Notable observation by your telescope")
    detail   = (
        f"{m.target_name} — {ttype} at mag {m.magnitude:.3f}±{m.uncertainty:.3f} "
        f"(BJD {m.bjd:.4f})"
    )
    now = _now()
    for owner in owners:
        try:
            db.execute(
                """INSERT INTO member_highlights
                       (user_id, node_id, measurement_id, target_name, target_type,
                        bjd, magnitude, headline, detail, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (owner["user_id"], node_id, measurement_id, m.target_name, ttype,
                 m.bjd, m.magnitude, headline, detail, now),
            )
            logger.info("Highlight created for %s: %s", owner["user_id"], headline)
        except Exception as exc:
            logger.warning("Could not create highlight: %s", exc)


# ── Cross-validation ───────────────────────────────────────────────────────────

def cross_validate(target_name: str, bjd: float,
                   filter_name: Optional[str] = None) -> None:
    """
    Compare all measurements of a target within the co-temporal window around
    `bjd`, across nodes.  Marks each as consistent / outlier / single.

    Only measurements in the *same filter* are compared: a B-band point can
    legitimately sit several tenths of a magnitude from the V-band median
    purely from stellar colour, and must not be flagged as an outlier for it.
    """
    if filter_name:
        rows = db.query(
            """SELECT id, node_id, magnitude, uncertainty FROM measurements
               WHERE target_name = %s AND bjd BETWEEN %s AND %s AND filter = %s""",
            (target_name, bjd - XVAL_WINDOW_DAYS, bjd + XVAL_WINDOW_DAYS,
             filter_name),
        )
    else:
        rows = db.query(
            """SELECT id, node_id, magnitude, uncertainty FROM measurements
               WHERE target_name = %s AND bjd BETWEEN %s AND %s""",
            (target_name, bjd - XVAL_WINDOW_DAYS, bjd + XVAL_WINDOW_DAYS),
        )
    if len(rows) < 2:
        for r in rows:
            db.execute("UPDATE measurements SET validation_status='single' WHERE id=%s",
                       (r["id"],))
        return

    mags = [r["magnitude"] for r in rows]
    median = statistics.median(mags)
    for r in rows:
        dev = abs(r["magnitude"] - median)
        sigma = max(0.02, r["uncertainty"])
        status = ("outlier"
                  if dev > XVAL_OUTLIER_MAG and dev > 3.0 * sigma
                  else "consistent")
        db.execute("UPDATE measurements SET validation_status=%s WHERE id=%s",
                   (status, r["id"]))
        if status == "outlier":
            logger.warning("Cross-validation outlier: %s on %s — %.3f vs median %.3f",
                           r["node_id"], target_name, r["magnitude"], median)
            incidents.log(
                r["node_id"],
                "cross_validation_outlier",
                severity="warning",
                target_name=target_name,
                measurement_id=r["id"],
                detail={
                    "magnitude": r["magnitude"],
                    "median": median,
                    "deviation": dev,
                    "uncertainty": r["uncertainty"],
                },
            )


# ── Light curves ───────────────────────────────────────────────────────────────

def light_curve(target_name: str, days: float = 365.0) -> list:
    """Usable (not poor, not outlier) measurements of a target, time-ordered."""
    rows = db.query(
        """SELECT node_id, bjd, magnitude, uncertainty, filter, airmass, snr,
                  quality_flag, validation_status, aavso_submitted, received_at,
                  network_magnitude, network_uncertainty, calibration_state,
                  calibration_model_version, magnitude_system
           FROM measurements
           WHERE target_name = %s AND validation_status != 'outlier'
             AND quality_flag IN ('good', 'acceptable')
           ORDER BY bjd""",
        (target_name,),
    )
    if days and rows:
        latest = max(r["bjd"] for r in rows)
        rows = [r for r in rows if latest - r["bjd"] <= days]
    for row in rows:
        applied = row.get("calibration_state") == "applied" and row.get("network_magnitude") is not None
        row["effective_magnitude"] = (row["network_magnitude"] if applied else row["magnitude"])
        row["effective_uncertainty"] = (row.get("network_uncertainty")
                                        if applied and row.get("network_uncertainty") is not None
                                        else row["uncertainty"])
    return rows


def compute_consensus(target_name: str, bjd_center: float,
                      filter_name: Optional[str] = None) -> Optional[dict]:
    """
    Inverse-variance-weighted consensus of all consistent co-temporal measurements.

    Returns a dict with bjd, magnitude, uncertainty, n_nodes, node_ids when 2+
    consistent measurements exist in the cross-validation window; else None.
    Pass filter_name to keep the average single-band — averaging magnitudes
    across different filters produces a value in no physical system.
    """
    sql = """SELECT node_id, bjd, magnitude, uncertainty FROM measurements
           WHERE target_name = %s
             AND bjd BETWEEN %s AND %s
             AND validation_status = 'consistent'
             AND quality_flag IN ('good', 'acceptable')"""
    params: tuple = (target_name,
                     bjd_center - XVAL_WINDOW_DAYS,
                     bjd_center + XVAL_WINDOW_DAYS)
    if filter_name:
        sql += " AND filter = %s"
        params = params + (filter_name,)
    rows = db.query(sql, params)
    if len(rows) < 2:
        return None

    weights  = [1.0 / max(r["uncertainty"] ** 2, 1e-6) for r in rows]
    w_total  = sum(weights)
    mag_mean = sum(w * r["magnitude"] for w, r in zip(weights, rows)) / w_total
    bjd_mean = sum(w * r["bjd"] for w, r in zip(weights, rows)) / w_total

    formal_unc  = 1.0 / math.sqrt(w_total)
    scatter     = statistics.stdev([r["magnitude"] for r in rows])
    uncertainty = max(formal_unc, scatter / math.sqrt(len(rows)))

    node_ids = sorted({r["node_id"] for r in rows})
    return {
        "bjd":         round(bjd_mean, 6),
        "magnitude":   round(mag_mean, 4),
        "uncertainty": round(uncertainty, 4),
        "n_nodes":     len(node_ids),
        "node_ids":    node_ids,
    }


def consensus_light_curve(target_name: str, days: float = 365.0) -> list:
    """
    Time-ordered list of consensus points for epochs where 2+ consistent
    measurements exist in the same co-temporal window (~43 min).
    """
    rows = db.query(
        """SELECT bjd, filter FROM measurements
           WHERE target_name = %s AND validation_status = 'consistent'
             AND quality_flag IN ('good', 'acceptable')
           ORDER BY filter, bjd""",
        (target_name,),
    )
    if not rows:
        return []
    if days:
        latest = max(r["bjd"] for r in rows)
        rows = [r for r in rows if latest - r["bjd"] <= days]

    # Cluster per filter so a consensus point never averages different bands.
    clusters: list[tuple[float, Optional[str]]] = []
    for r in rows:
        filt = r.get("filter")
        if (not clusters or clusters[-1][1] != filt
                or r["bjd"] - clusters[-1][0] > XVAL_WINDOW_DAYS):
            clusters.append((r["bjd"], filt))

    points = []
    for c_bjd, c_filt in clusters:
        p = compute_consensus(target_name, c_bjd, c_filt)
        if p:
            p["filter"] = c_filt
            points.append(p)
    points.sort(key=lambda p: p["bjd"])
    return points


# ── Patrol alert storage ───────────────────────────────────────────────────────

def store_patrol_alerts(measurement_id: int, node_id: str,
                        target_name: str, bjd: float,
                        alerts: list) -> None:
    """Persist transient patrol detections linked to an ingested measurement."""
    now = _now()
    for a in alerts:
        try:
            db.execute(
                """INSERT INTO patrol_detections
                       (measurement_id, node_id, target_name, bjd,
                        ra_deg, dec_deg, est_mag, catalog_mag, delta_mag,
                        alert_type, detected_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING""",
                (measurement_id, node_id, target_name, bjd,
                 a.get("ra_deg"), a.get("dec_deg"),
                 a.get("est_mag"), a.get("catalog_mag"), a.get("delta_mag"),
                 a.get("alert_type", "unknown"), now),
            )
            logger.info(
                "Patrol alert stored: %s at (%.4f, %.4f) type=%s",
                target_name, a.get("ra_deg", 0), a.get("dec_deg", 0),
                a.get("alert_type"),
            )
        except Exception as exc:
            logger.warning("Could not store patrol alert: %s", exc)


# ── AAVSO batch submission ─────────────────────────────────────────────────────

def mark_batch_measurements(batch_id: int) -> None:
    """Mark the observations written in a batch file as sent to AAVSO.

    Reads them back from the stored file text, so batches made before this
    existed are covered too. Older batches carry no ``bjd_tdb`` note: their
    formatter wrote ``#DATE=BJD`` and put the barycentric timestamp in the
    DATE column, so that column is read when the header says the dates are
    BJD. An HJD column is ~68 s away from the BJD and is never stored as one.

    A batch is only marked reconciled when every observation in it was
    matched. Leaving it unreconciled keeps the unmatched rows pending, so
    they are neither silently skipped nor sent twice.
    """
    batch = db.query_one("SELECT file_text FROM aavso_batches WHERE id = %s",
                         (batch_id,))
    lines = ((batch or {}).get("file_text") or "").splitlines()
    date_scale = ""
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("#"):
            break
        if stripped.upper().startswith("#DATE="):
            date_scale = stripped[len("#DATE="):].strip().upper()
            break
    sent = []
    unmatched = 0
    for line in lines:
        fields = line.split(",", 14)
        if line.startswith("#") or len(fields) != 15:
            continue
        notes = dict(n.split("=", 1) for n in fields[14].split("|") if "=" in n)
        bjd = notes.get("bjd_tdb")
        if bjd is None and date_scale == "BJD":
            bjd = fields[1]
        try:
            sent.append((notes["node"], fields[0], fields[4], float(bjd)))
        except (KeyError, TypeError, ValueError):
            unmatched += 1
    if sent:
        db.executemany(
            """UPDATE measurements SET aavso_submitted = 1
                WHERE node_id = %s AND REPLACE(target_name, ',', ' ') = %s
                  AND COALESCE(NULLIF(filter, ''), 'CV') = %s
                  AND ABS(bjd - %s) < 0.000001""", sent)
    if unmatched:
        logger.warning(
            "Batch %s: %d observation(s) could not be matched to a "
            "measurement — leaving the batch unreconciled", batch_id, unmatched)
        return
    db.execute("UPDATE aavso_batches SET reconciled = 1 WHERE id = %s",
               (batch_id,))


def submit_pending_batch(config: dict) -> dict:
    """
    Collect every quality-filtered, validated, not-yet-submitted measurement,
    format them as one AAVSO Extended Format file under the network observer
    code, and POST to WebObs.

    Single-node measurements are held back for `single_node_holdback_hours`
    (default 6) to give other nodes a chance to confirm them first.
    """
    aavso_cfg = config.get("aavso", {})
    observer_code = (aavso_cfg.get("observer_code") or "").upper().strip()
    if not observer_code:
        return {"status": "skipped", "message": "aavso.observer_code not configured"}

    # Batches emailed by hand before their rows were marked.
    for b in db.query("SELECT id FROM aavso_batches "
                      "WHERE manually_submitted = 1 AND reconciled = 0"):
        mark_batch_measurements(b["id"])

    holdback_h = float(aavso_cfg.get("single_node_holdback_hours", 6.0))
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=holdback_h)).isoformat()

    rows = db.query(
        """SELECT m.*, t.ra_deg AS target_ra_deg, t.dec_deg AS target_dec_deg
             FROM measurements m
             LEFT JOIN targets t ON t.name = m.target_name
            WHERE m.aavso_submitted = 0
              AND m.quality_flag IN ('good', 'acceptable')
              AND (m.validation_status = 'consistent'
                   OR (m.validation_status = 'single' AND m.received_at < %s))
              -- Transit photometry belongs in AAVSO's exoplanet database, not
              -- in a variable-star file. Filtered here so it cannot fill the
              -- LIMIT and starve the rest.
              AND COALESCE(UPPER(t.target_type), '') <> 'EXOPLANET'
              AND m.target_name !~ %s
              AND m.bjd >= %s
            ORDER BY m.target_name, m.bjd LIMIT 500""",
        (cutoff, EXOPLANET_NAME_PATTERN,
         float(aavso_cfg.get("observed_after_jd") or 0)),
    )
    if not rows:
        return {"status": "empty", "message": "no pending measurements"}

    rows, undatable = _partition_by_reportable_date(rows)
    if undatable:
        logger.warning(
            "%d measurement(s) held back: no HJD and no target coordinates to "
            "convert one from", len(undatable))
    if not rows:
        return {"status": "empty",
                "message": "no pending measurements with a reportable date"}

    text = _format_batch(rows, observer_code, aavso_cfg)

    audit_dir = Path(aavso_cfg.get("audit_dir", "cloud_data/aavso_batches"))
    audit_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    file_path = audit_dir / f"batch_{stamp}.txt"
    file_path.write_text(text, encoding="utf-8")

    response_path = None
    if aavso_cfg.get("dry_run", True):
        status, accepted, rejected, message = "dry_run", 0, 0, "dry_run: saved, not POSTed"
    else:
        status, accepted, rejected, message, response_path = _post_batch(
            text, aavso_cfg.get("username", ""), aavso_cfg.get("password", ""),
            aavso_cfg.get("submit_url", _WEBOBS_URL),
            aavso_cfg=aavso_cfg, file_path=file_path)

    # dry_run never POSTs, so these measurements must stay pending -- marking
    # them submitted here would permanently exclude them once dry_run is
    # turned back off (the batch file is still written each run either way).
    if status == "accepted":
        db.executemany("UPDATE measurements SET aavso_submitted = 1 WHERE id = %s",
                       [(r["id"],) for r in rows])

    db.execute(
        """INSERT INTO aavso_batches
               (submitted_at, file_path, response_path, file_text, n_obs,
                status, accepted, rejected, message)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (_now(), str(file_path), response_path or "", text, len(rows),
         status, accepted, rejected, message),
    )
    logger.info("AAVSO batch: %d obs, status=%s (%s)", len(rows), status, message)
    _alert_if_undelivered(config, status, accepted, len(rows), message)
    return {"status": status, "n_obs": len(rows), "file_path": str(file_path),
            "response_path": response_path,
            "accepted": accepted, "rejected": rejected, "message": message}


def _alert_if_undelivered(config: dict, status: str, accepted: int,
                          n_obs: int, message: str) -> None:
    """Tell the operator when observations exist and AAVSO did not take them.

    Repeats every batch interval until fixed: an expired WebObs cookie would
    otherwise go unnoticed for weeks.
    """
    if status == "dry_run" or (status == "accepted" and accepted >= n_obs):
        return
    if status == "accepted":
        problem = f"AAVSO accepted only {accepted} of {n_obs} observations"
    else:
        problem = f"{n_obs} observation(s) did not reach AAVSO ({status})"
    ops_alerts.send(f"🔴 {problem}: {message}", config)


def check_aavso_access(config: dict) -> str:
    """Find out that AAVSO sign-in is broken before there is anything to send.

    A batch only signs in when observations are pending, so a wrong password or
    a changed page would otherwise first show on the night it matters.
    """
    cfg = config.get("aavso", {})
    if cfg.get("dry_run", True) or not (cfg.get("observer_code") or "").strip():
        return "skipped"
    result = aavso_webobs.check_access(cfg)
    if result.status != "ready":
        ops_alerts.send(f"🔴 AAVSO sign-in check failed: {result.message}", config)
        return result.status
    code = cfg["observer_code"].upper().strip()
    logger.info("AAVSO sign-in check passed: upload form found; observer code %s "
                "%s on the page", code,
                "appears" if code in result.response_text else "does not appear")
    return result.status


def _partition_by_reportable_date(rows: list) -> tuple:
    """Split rows into (reportable, undatable), filling in `_hjd` on the first.

    The Extended Format's #DATE= accepts JD, HJD or EXCEL — not the BJD_TDB the
    pipeline records. Nodes now upload an HJD with every measurement; anything
    older is converted here from its BJD using the target's coordinates. A row
    with neither is held back rather than submitted with a timestamp that is
    ~68 s wrong, and stays unsubmitted so it can be recovered later.
    """
    reportable, undatable = [], []
    for r in rows:
        hjd = r.get("hjd")
        if not hjd:
            ra, dec = r.get("target_ra_deg"), r.get("target_dec_deg")
            if r.get("bjd") and ra is not None and dec is not None:
                try:
                    from src.timescales import hjd_utc_from_bjd_tdb
                    hjd = hjd_utc_from_bjd_tdb(float(r["bjd"]), float(ra), float(dec))
                except Exception as exc:
                    logger.warning("HJD conversion failed for %s bjd=%s: %s",
                                   r.get("target_name"), r.get("bjd"), exc)
                    hjd = None
        if hjd:
            r["_hjd"] = float(hjd)
            reportable.append(r)
        else:
            undatable.append(r)
    return reportable, undatable


def _format_batch(rows: list, observer_code: str, aavso_cfg: dict) -> str:
    """AAVSO Extended File Format document for many observations.
    Mirrors aavso_submission._format_extended on the node, plus per-row node id.

    Rows must already carry `_hjd` (see _partition_by_reportable_date)."""
    chart_id = aavso_cfg.get("chart_id", "na") or "na"
    lines = [
        "#TYPE=Extended",
        f"#OBSCODE={observer_code}",
        f"#SOFTWARE={_SOFTWARE_ID}",
        "#DELIM=,",
        "#DATE=HJD",
        "#OBSTYPE=CCD",
        "#NAME,DATE,MAG,MERR,FILT,TRANS,MTYPE,CNAME,CMAG,KNAME,KMAG,AMASS,GROUP,CHART,NOTES",
    ]
    for r in rows:
        name = str(r["target_name"]).replace(",", " ")
        amass = f"{r['airmass']:.2f}" if r["airmass"] is not None else "na"
        applied = (r.get("calibration_state") == "applied"
                   and r.get("network_magnitude") is not None)
        magnitude = r["network_magnitude"] if applied else r["magnitude"]
        uncertainty = (r.get("network_uncertainty")
                       if applied and r.get("network_uncertainty") is not None
                       else r["uncertainty"])
        notes = "|".join([
            f"node={r['node_id']}",
            f"snr={r['snr'] if r['snr'] is not None else 'na'}",
            f"comp={r['comparison_stars']}",
            f"zp_scatter={r['zp_scatter'] if r['zp_scatter'] is not None else 'na'}",
            f"xval={r['validation_status']}",
            f"quality={r['quality_flag']}",
            f"cal={r.get('calibration_model_version') or 'raw'}",
            # DATE is HJD_UTC because the format demands it; the barycentric
            # timestamp the science actually uses rides along in the notes.
            f"bjd_tdb={r['bjd']:.6f}",
        ])
        lines.append(",".join([
            name, f"{r['_hjd']:.6f}",
            f"{magnitude:.3f}", f"{uncertainty:.3f}",
            r["filter"] or "CV",
            "NO", "DIFF",
            "ENSEMBLE", "na", "na", "na",
            amass, "na", chart_id, notes,
        ]))
    return "\n".join(lines) + "\n"


def _post_batch(text: str, username: str, password: str, url: str,
                aavso_cfg: dict = None, file_path: Path | None = None) -> tuple:
    """Upload a batch through WebObs 2.0.

    Returns (status, accepted, rejected, message, response_path) — response_path
    is the file the raw response body was persisted to (mirroring the node's
    ``*_response.txt``), or None when there was no response to save (no
    credentials, request exception) or the save itself failed.

    The transport is the same session-based submitter the node uses
    (``aavso_webobs``): WebObs 1.0's form endpoint was retired on 2025-06-06 and
    the documented API is read-only, so the batch goes in through the
    authenticated submission page.
    """
    cfg = dict(aavso_cfg or {})
    cfg.setdefault("username", username)
    cfg.setdefault("password", password)
    if url:
        cfg.setdefault("submit_url", url)
    if not any((cfg.get("username"), cfg.get("password"), cfg.get("session_cookie"))):
        return "skipped", 0, 0, "aavso credentials not configured", None

    result = aavso_webobs.submit(text, "aavso_batch.txt", cfg)

    # Always log status + body snippet, on every path — success, non-2xx or
    # unrecognised body (issue #87).
    logger.info(
        "WebObs batch HTTP %s content-type=%s body=%.500s",
        result.http_status, result.content_type or "-",
        (result.response_text or "").replace("\n", " ")[:500],
    )

    # Persist raw response beside the batch file (mirror node *_response.txt),
    # regardless of status, so operators/MCP tooling can audit outcomes.
    response_path = None
    if file_path is not None and result.response_text:
        try:
            resp_path = Path(str(file_path) + "_response.txt")
            resp_path.write_text(result.response_text, encoding="utf-8")
            response_path = str(resp_path)
        except OSError as exc:
            logger.warning("Could not save WebObs batch response file: %s", exc)

    return (result.status, result.accepted, result.rejected,
            result.message, response_path)


# ── Raw image storage ──────────────────────────────────────────────────────────

def store_raw_image(node_id: str, filename: str, data: bytes,
                    config: dict) -> Optional[str]:
    """Save an uploaded FITS under cloud_data/raw_images/<node>/<date>/.
    Returns the stored path, or None on failure / oversize."""
    max_mb = float(config.get("storage", {}).get("max_image_mb", 64))
    if len(data) > max_mb * 1024 * 1024:
        logger.warning("Raw image from %s rejected — %.1f MB exceeds limit",
                       node_id, len(data) / 1e6)
        incidents.log(
            node_id,
            "raw_image_rejected",
            severity="warning",
            detail={"filename": filename, "size_mb": len(data) / 1e6, "max_mb": max_mb},
        )
        return None
    safe = secure_filename(filename) or "image.fits"
    safe_node_id = secure_filename(node_id)
    if not safe_node_id:
        logger.warning("Rejected raw image with invalid node identifier")
        return None
    root = Path(config.get("storage", {}).get("raw_image_dir", "cloud_data/raw_images"))
    day_dir = root / safe_node_id / datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        day_dir.mkdir(parents=True, exist_ok=True)
        path = day_dir / safe
        path.write_bytes(data)
        return str(path)
    except OSError as exc:
        logger.error("Could not store raw image: %s", exc)
        incidents.log(
            node_id,
            "raw_image_storage_failed",
            severity="error",
            detail={"filename": filename, "error": str(exc)},
        )
        return None


def prune_raw_images(config: dict) -> int:
    """Delete raw images older than the retention window. Returns files removed."""
    storage = config.get("storage", {})
    root = Path(storage.get("raw_image_dir", "cloud_data/raw_images"))
    days = float(storage.get("raw_image_retention_days", 14))
    if not root.is_dir():
        return 0
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    removed = 0
    for f in root.rglob("*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        logger.info("Pruned %d raw images older than %.0f days", removed, days)
    return removed
