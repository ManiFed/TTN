#!/usr/bin/env python3
"""
Active scoring and scheduler parameters.

Config seeds the values; a row in the tuning_state table, if present, overrides
them.  The nightly AI weight monitor that used to rewrite that row has been
archived (see docs/ARCHIVED_FEATURES.md).
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from cloud import db, objective
from cloud.chorus import params as chorus_defaults

logger = logging.getLogger("cloud.tuning")

# Canonical default observability sub-weights.  scoring.py imports these.
# Keep in sync with cloud/config.yaml scoring.observability_weights (that file
# is only the seed; this dict is the fallback when no seed and no DB row exist).
DEFAULT_OBS_WEIGHTS = {
    "light_pollution": 0.20,
    "weather":         0.25,
    "moon":            0.15,
    "airmass":         0.15,
    "window":          0.15,
    "telescope":       0.10,
}

OBS_KEYS = tuple(DEFAULT_OBS_WEIGHTS.keys())

# Composite (top-level) score weights — previously fixed in scoring.DEFAULT_WEIGHTS.
DEFAULT_COMPOSITE_WEIGHTS = {
    "brightness": 0.20,
    "science":    0.25,
    "time":       0.15,
    "coverage":   0.15,
    "observe":    0.25,
    "roi":        0.10,
}
COMPOSITE_KEYS = tuple(DEFAULT_COMPOSITE_WEIGHTS.keys())

# Slot-quality and coordination defaults are owned by cloud.objective (the hot
# path that consumes them); tuning re-exports them so all params share one source.
DEFAULT_SLOT_WEIGHTS = objective.DEFAULT_SLOT_WEIGHTS
SLOT_KEYS = tuple(DEFAULT_SLOT_WEIGHTS.keys())
DEFAULT_COORD_PARAMS = objective.DEFAULT_COORD_PARAMS
COORD_KEYS = tuple(DEFAULT_COORD_PARAMS.keys())

# CHORUS hyperparameters (the information-theoretic coordinator, CHORUS.md §7
# Ring 1).  Defaults/bounds are owned by cloud.chorus.params; changes to this
# group are additionally gated by a deterministic counterfactual backtest.
DEFAULT_CHORUS_PARAMS = dict(chorus_defaults.DEFAULTS)
CHORUS_KEYS = tuple(DEFAULT_CHORUS_PARAMS.keys())
CHORUS_BOUNDS = dict(chorus_defaults.BOUNDS)

# The three weight groups are normalized (sum to 1, trust-region step). The
# scalar groups (coordination knobs, chorus hyperparameters) are free scalars,
# clamped per-key within max_delta_coord and the bounds below.
WEIGHT_GROUPS = {
    "composite":     (DEFAULT_COMPOSITE_WEIGHTS, COMPOSITE_KEYS),
    "observability": (DEFAULT_OBS_WEIGHTS, OBS_KEYS),
    "slot_quality":  (DEFAULT_SLOT_WEIGHTS, SLOT_KEYS),
}
SCALAR_GROUP = "coordination"      # legacy name, kept for old callers/tests
SCALAR_GROUPS = {
    "coordination": (DEFAULT_COORD_PARAMS, COORD_KEYS),
    "chorus":       (DEFAULT_CHORUS_PARAMS, CHORUS_KEYS),
}
ALL_GROUPS = tuple(WEIGHT_GROUPS) + tuple(SCALAR_GROUPS)

COORD_BOUNDS = {
    "redundancy_decay":            (0.10, 0.95),
    "redundancy_diversity_sep":    (10.0, 180.0),
    "cadence_bonus_strength":      (0.0, 1.0),
    "slew_cost_weight":            (0.0, 5.0),
    "slew_deg_per_s":              (0.5, 10.0),
    "slew_settle_s":               (0.0, 120.0),
    "filter_change_cost_s":        (0.0, 600.0),
    "meridian_flip_cost_s":        (0.0, 600.0),
    "preferred_target_boost":      (0.0, 0.5),
    "robustness_cloud_relax":      (0.0, 0.5),
    "slot_quality_floor":          (0.0, 0.95),
    "local_search_aggressiveness": (0.0, 4.0),
}




def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Active param source-of-truth (read path — keep dependency-free) ──────────────

def _default_params(config: dict) -> dict:
    """All parameter groups seeded from config.yaml layered over the canonical
    defaults — the state the system runs with before the monitor changes
    anything (behavior identical to the pre-tuning system)."""
    sc = config.get("scoring", {})
    sch = config.get("scheduler", {})
    raw = {
        "composite":     {**DEFAULT_COMPOSITE_WEIGHTS, **(sc.get("weights") or {})},
        "observability": {**DEFAULT_OBS_WEIGHTS, **(sc.get("observability_weights") or {})},
        "slot_quality":  {**DEFAULT_SLOT_WEIGHTS, **(sc.get("slot_quality_weights") or {})},
        "coordination":  {**DEFAULT_COORD_PARAMS, **(sch.get("coordination") or {})},
        "chorus":        {**DEFAULT_CHORUS_PARAMS, **(sch.get("chorus_params") or {})},
    }
    return _canonical(raw)


def _canonical(params: dict) -> dict:
    """Keep only the known keys per group, coerced to float, filling any gap
    from the defaults."""
    out: dict = {}
    for group, (defaults, keys) in WEIGHT_GROUPS.items():
        src = params.get(group, {}) or {}
        out[group] = {k: float(src.get(k, defaults[k])) for k in keys}
    for group, (defaults, keys) in SCALAR_GROUPS.items():
        src = params.get(group, {}) or {}
        out[group] = {k: float(src.get(k, defaults[k])) for k in keys}
    return out


def _load_params() -> dict | None:
    row = db.query_one("SELECT params, obs_weights FROM tuning_state WHERE id = 1")
    if not row:
        return None
    stored = db.loads(row.get("params"), None)
    if stored:
        return stored
    # Continuity: an existing obs_weights-only row from the pre-network system.
    legacy = db.loads(row.get("obs_weights"), None)
    if legacy:
        return {"observability": legacy}
    return None


def _write_params(params: dict) -> None:
    """Persist all groups; mirror observability into the legacy column so any
    old reader still works."""
    db.execute(
        """INSERT INTO tuning_state (id, params, obs_weights, updated_at)
           VALUES (1, %s, %s, %s)
           ON CONFLICT(id) DO UPDATE SET
               params      = excluded.params,
               obs_weights = excluded.obs_weights,
               updated_at  = excluded.updated_at""",
        (json.dumps(params), json.dumps(params.get("observability", {})), _now()),
    )


def active_params(config: dict) -> dict:
    """
    The live tunable parameters (all groups), read fresh from the DB.

    On first call the row is seeded from config.yaml layered over the canonical
    defaults, so behavior is identical to the pre-tuning system until the monitor
    changes anything.  Stored values are merged over the seed so a newly-added
    param key picks up its default without a manual migration.
    """
    seed = _default_params(config)
    stored = _load_params()
    if stored is None:
        _write_params(seed)
        logger.info("Seeded tuning_state params from config")
        return seed
    # Merge stored over seed (per group/key), then canonicalize.
    merged = {g: {**seed.get(g, {}), **(stored.get(g, {}) or {})}
              for g in ALL_GROUPS}
    return _canonical(merged)


def active_obs_weights(config: dict) -> dict:
    """The live observability sub-weights (one group of active_params)."""
    return active_params(config)["observability"]


def active_composite_weights(config: dict) -> dict:
    """The live composite (top-level) score weights."""
    return active_params(config)["composite"]
