"""Stable response fingerprints for the network calibration mesh."""

from __future__ import annotations

import hashlib
import json


def resolve_band(phot: dict, frame_filter: str | None) -> tuple[str, str] | None:
    """Map a frame's FILTER to ``(reporting_band, physical_filter)``.

    Comparison magnitudes are catalogued in the configured band, so a frame
    may only be reported under a band they actually support: the configured
    ``filter_name`` itself, or a wheel slot listed in ``photometry.filter_bands``
    (``{"LP": "CV"}``). Anything else returns ``None`` (unsupported).
    """
    configured = str(phot.get("filter_name") or "CV")
    name = str(frame_filter or "").strip()
    if not name or name.lower() == configured.lower():
        # Same band as configured: keep the configured physical identity.
        return configured, str(phot.get("filter_id") or configured)
    mapping = {str(k).lower(): str(v)
               for k, v in (phot.get("filter_bands") or {}).items()}
    band = mapping.get(name.lower())
    if band is None:
        return None
    return band, name  # mapped slot: its own physical identity


def with_filter(config: dict, filter_name: str | None) -> dict:
    """Copy of ``config`` whose photometry block names the band and physical
    filter a frame was actually shot through (its FITS ``FILTER``)."""
    name = str(filter_name or "").strip()
    if not name:
        return config
    phot = dict(config.get("photometry") or {})
    resolved = resolve_band(phot, name)
    if resolved is None:
        band, physical = name, name
    else:
        band, physical = resolved
    phot["filter_name"] = band
    phot["filter_id"] = physical
    return {**config, "photometry": phot}


def response_descriptor(config: dict, node_id: str = "") -> dict:
    """Return the auditable fields that define one instrumental response."""
    phot = config.get("photometry") or {}
    obs = config.get("observatory") or {}
    tel = config.get("telescope") or {}
    cam = config.get("camera") or {}
    return {
        "node_id": node_id or phot.get("node_id", ""),
        "telescope_model": obs.get("telescope") or tel.get("model") or "",
        "telescope_identity": (obs.get("telescope_id") or tel.get("serial_number")
                               or tel.get("unique_id") or ""),
        "camera_model": obs.get("instrument") or cam.get("model") or "",
        "sensor_identity": (cam.get("sensor_id") or cam.get("serial_number")
                            or cam.get("sensor_name") or obs.get("sensor_id") or ""),
        "filter": phot.get("filter_name", "CV"),
        "physical_filter": phot.get("filter_id") or phot.get("filter_name", "CV"),
        "gain": phot.get("gain"),
        "binning": cam.get("binning", 1),
        "pixel_scale": phot.get("pixel_scale"),
        "hardware_characterization_version": phot.get(
            "hardware_characterization_version", "1"),
        "processing": {
            "mode": phot.get("processing_mode", "aperture_photometry"),
            "aperture_factor": phot.get("aperture_factor"),
            "bjd_midpoint_correction": phot.get("bjd_midpoint_correction", True),
        },
    }


def response_fingerprint(config: dict, node_id: str = "") -> str:
    """Hash only fields that can materially change a photometric response."""
    payload = response_descriptor(config, node_id)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "resp_" + hashlib.sha256(canonical.encode()).hexdigest()[:20]


def response_family(config: dict) -> str:
    """Equipment-family prior identity; deliberately excludes node identity."""
    phot = config.get("photometry") or {}
    obs = config.get("observatory") or {}
    cam = config.get("camera") or {}
    payload = {
        "telescope_model": obs.get("telescope") or "",
        "camera_model": obs.get("instrument") or cam.get("model") or "",
        "sensor_name": cam.get("sensor_name") or "",
        "filter": phot.get("filter_name", "CV"),
        "gain": phot.get("gain"), "binning": cam.get("binning", 1),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "family_" + hashlib.sha256(canonical.encode()).hexdigest()[:16]
