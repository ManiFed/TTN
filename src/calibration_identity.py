"""Stable response fingerprints for the network calibration mesh."""

from __future__ import annotations

import hashlib
import json


#: Slot names that mean "no colour filter", only an IR (or UV/IR) blocker or
#: nothing at all. A frame through one of these is a clear frame, which AAVSO
#: takes as CV when its comparison stars are V magnitudes. Compared after
#: dropping case, spaces and the characters ``-_/.`` ("UV/IR Cut" -> "uvircut").
CLEAR_SLOT_NAMES = frozenset({
    "clear", "none", "open", "empty", "nofilter", "unfiltered",
    "l", "lum", "luminance",
    "ir", "ircut", "irc", "irblock", "irblocker", "irfilter",
    "uvir", "uvircut", "uvirblock", "uvirblocker", "ircutfilter",
})

#: The band a clear slot is reported under.
CLEAR_BAND = "CV"


def _squash(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch not in " -_/.")


def is_clear_slot(name: str | None) -> bool:
    """True when a wheel slot's name says it holds no colour filter."""
    return _squash(str(name or "")) in CLEAR_SLOT_NAMES


def resolve_band(phot: dict, frame_filter: str | None) -> tuple[str, str] | None:
    """Map a frame's FILTER to ``(reporting_band, physical_filter)``.

    Comparison magnitudes are catalogued in the configured band, so a frame
    may only be reported under a band they actually support. In order:

    1. ``photometry.filter_bands`` (``{"LP": "CV"}``) wins for any slot it
       names. A slot mapped to null or "" is never measured.
    2. The configured ``filter_name`` itself (or no FILTER at all).
    3. A clear slot (no colour filter, or only an IR blocker: "IR Cut",
       "UV/IR Cut", "Clear", "L") when the configured band is CV, the band for
       clear frames reduced with V comparison stars. This is what a Seestar's
       IR-cut slot is, whatever its driver calls it.

    Anything else, such as a light-pollution or narrowband slot, a dark slot
    or a real colour filter, returns ``None`` (unsupported): it would be
    misreported under the configured band.
    """
    configured = str(phot.get("filter_name") or "CV")
    name = str(frame_filter or "").strip()
    mapping = {str(k).strip().lower(): v
               for k, v in (phot.get("filter_bands") or {}).items()}
    if name and name.lower() in mapping:
        band = mapping[name.lower()]
        band = str(band).strip() if band is not None else ""
        if not band or band.lower() in ("none", "null"):
            return None
        return band, name  # mapped slot: its own physical identity
    if not name or name.lower() == configured.lower():
        # Same band as configured: keep the configured physical identity.
        return configured, str(phot.get("filter_id") or configured)
    if configured.upper() == CLEAR_BAND and is_clear_slot(name):
        return CLEAR_BAND, name
    return None


def describe_slots(phot: dict, names) -> dict:
    """``{slot: band or None}``: what each wheel slot's frames are reported as."""
    out = {}
    for n in names or []:
        resolved = resolve_band(phot, str(n))
        out[str(n)] = resolved[0] if resolved else None
    return out


def unsupported_filter_message(phot: dict, frame_filter: str) -> str:
    """Why a frame's filter is refused, and the config line that would fix it."""
    configured = str(phot.get("filter_name") or "CV")
    return (f"frame FILTER '{frame_filter}' has no comparison-star calibration: "
            f"comparison stars are in '{configured}', and '{frame_filter}' is "
            f"not known to be the same band, so it would be misreported. If this "
            f"slot really is {configured} (for example a clear or IR-cut slot "
            f"under another name), add it to photometry.filter_bands, e.g. "
            f"filter_bands: {{'{frame_filter}': {configured}}}")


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
