"""
Why each night went the way it did.

The goal this serves: one node, run by someone outside the team, producing
usable data every clear night without help. That needs two things the old
"missed night" notice could not give:

  * a measurement: of the nights that were clear and not stood down, how many
    produced data. Clouded and stood-down nights are not failures and must not
    count against a node.
  * a reason: "computer was asleep" and "telescope was unreachable" need
    different fixes, by different people. A generic "check the node" helps
    nobody who is not technical.

gather() reads what the cloud already has; classify() is a pure function of
that evidence so every rule is testable without a database.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from cloud import db

logger = logging.getLogger("cloud.night_verdict")

#: Dark time below this means the agent was not running through the night.
MIN_DARK_S = 30 * 60
#: Share of dark time reported clouded that makes the night a weather loss.
CLOUDED_SHARE = 0.6
#: Time spent slewing/exposing that counts as "it tried to observe".
MIN_OBSERVING_S = 10 * 60

_UNREACHABLE_EVENTS = {"telescope_unreachable", "device_disconnect",
                       "emergency_park", "cloud_disconnect_park"}
_SOFTWARE_EVENTS = {"schedule_crashed", "plan_rejected", "work_starved",
                    "schedule_abandoned_before_dark", "photometry_queue_full",
                    "photometry_dead_lettered", "config_parse_recovered"}
_DATA_EVENTS = {"photometry_failed", "imaging_failed", "exposure_failed",
                "slew_failed", "plate_solve_failed"}

#: verdict → (counts as a clear night, success, owner should be told,
#:            owner title, owner fix)
_META = {
    "observed": (True, True, False, "", ""),
    "stood_down": (False, False, False, "", ""),
    "clouded": (False, False, False, "", ""),
    "unknown": (False, False, False, "", ""),
    "no_plan": (True, False, False, "", ""),
    "computer_asleep": (
        True, False, True,
        "Your computer went to sleep last night",
        "Your telescope's computer needs to stay awake overnight. Open the "
        "Telescope Net app once to turn sleep prevention back on, and keep the "
        "computer plugged in."),
    "node_offline": (
        True, False, True,
        "Your telescope's computer was offline last night",
        "Check that the computer was on, the Telescope Net app was running, and "
        "the internet was working. Leaving the computer on and plugged in "
        "overnight is all it needs."),
    "telescope_unreachable": (
        True, False, True,
        "We couldn't reach your telescope last night",
        "Make sure the Seestar is switched on and joined to your home Wi-Fi "
        "(Station mode). If its own app shows it connected but we still can't "
        "reach it, restart it from the Seestar app: Settings, then Restart."),
    "no_usable_data": (
        True, False, False,
        "Your telescope observed, but the images weren't usable",
        "Nothing for you to do yet. We're looking at the images to see why."),
    "idle": (
        True, False, False,
        "Your telescope was online but didn't observe",
        "Nothing for you to do yet. We're looking into it."),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def night_window(night: str, utc_offset_hours: float) -> tuple[str, str]:
    """UTC ISO bounds of local 18:00 on `night` → 06:00 the next morning.

    Same window as cloud.nights.generate_night_summary.
    """
    start = datetime.strptime(night, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return ((start + timedelta(hours=18 - utc_offset_hours)).isoformat(),
            (start + timedelta(hours=30 - utc_offset_hours)).isoformat())


def gather(node: dict, night: str) -> dict:
    """Everything the cloud knows about one node's night."""
    from cloud import live, registry

    node_id = node["node_id"]
    offset = float(node.get("utc_offset_hours") or 0.0)
    start, end = night_window(night, offset)

    counts = db.query_one(
        """SELECT COUNT(*) AS n,
                  COUNT(*) FILTER (WHERE quality_flag IN ('good','acceptable')) AS usable,
                  COUNT(*) FILTER (WHERE aavso_submitted = 1
                                      OR validation_status = 'consistent') AS accepted
             FROM measurements
            WHERE node_id = %s AND received_at >= %s AND received_at < %s""",
        (node_id, start, end)) or {}
    events = [r["incident_type"] for r in db.query(
        """SELECT incident_type FROM reliability_incidents
            WHERE node_id = %s AND occurred_at >= %s AND occurred_at < %s""",
        (node_id, start, end))]
    has_plan = db.query_one(
        "SELECT 1 AS x FROM plans WHERE node_id = %s AND night = %s LIMIT 1",
        (node_id, night)) is not None
    reports_state = db.query_one(
        "SELECT 1 AS x FROM node_live_state WHERE node_id = %s",
        (node_id,)) is not None
    util = live.utilization_for(node_id, night) or {}
    try:
        hold = db.query_one(
            "SELECT 1 AS x FROM night_intents WHERE node_id = %s AND night = %s"
            " AND status = 'weather_hold'", (node_id, night)) is not None
    except Exception as exc:  # table absent on an un-migrated database
        logger.debug("Could not read weather hold for %s: %s", node_id, exc)
        hold = False

    return {
        "night": night,
        "n_measurements": int(counts.get("n") or 0),
        "n_usable": int(counts.get("usable") or 0),
        "n_accepted": int(counts.get("accepted") or 0),
        "opted_out": night in registry.opted_out_nights(node_id, node, window_days=40),
        "weather_hold": hold,
        "has_plan": has_plan,
        "reports_state": reports_state,
        "dark_s": float(util.get("dark_s") or 0.0),
        "observing_s": float(util.get("observing_s") or 0.0),
        "clouded_s": float(util.get("clouded_s") or 0.0),
        "idle_s": float(util.get("idle_s") or 0.0),
        "events": sorted(set(events)),
    }


def classify(ev: dict) -> str:
    """The one verdict that best explains the night. Order matters: the first
    rule that fits wins, most certain first."""
    events = set(ev.get("events") or ())
    if ev.get("n_usable", 0) > 0:
        return "observed"
    if ev.get("opted_out"):
        return "stood_down"
    if ev.get("weather_hold"):
        # The cloud held the night for clouds or rain: the node correctly stayed
        # idle, so this is weather, not a fault.
        return "clouded"
    if "host_slept" in events:
        return "computer_asleep"
    if ev.get("dark_s", 0.0) < MIN_DARK_S:
        # No dark-time accounting: either the agent was down, or it is an old
        # agent that never reports live state and we cannot tell anything.
        if not ev.get("reports_state") and not events:
            return "unknown"
        return "node_offline"
    if ev.get("clouded_s", 0.0) >= CLOUDED_SHARE * ev["dark_s"]:
        return "clouded"
    if not ev.get("has_plan"):
        return "no_plan"
    if ev.get("observing_s", 0.0) >= MIN_OBSERVING_S:
        return "no_usable_data"
    if events & _UNREACHABLE_EVENTS:
        return "telescope_unreachable"
    return "idle"


def describe(verdict: str, ev: dict) -> dict:
    """Verdict plus everything a reader needs: owner message, operator line."""
    counts, success, notify, title, fix = _META[verdict]
    hours = lambda s: round(s / 3600.0, 1)  # noqa: E731
    clues = sorted(set(ev.get("events") or ())
                   & (_UNREACHABLE_EVENTS | _SOFTWARE_EVENTS | _DATA_EVENTS
                      | {"host_slept"}))
    operator = {
        "observed": f"{ev.get('n_usable', 0)} usable, {ev.get('n_accepted', 0)} accepted",
        "stood_down": "member stood down",
        "clouded": f"clouded {hours(ev.get('clouded_s', 0))}h of {hours(ev.get('dark_s', 0))}h dark",
        "unknown": "agent reports no live state; cannot judge",
        "no_plan": "online and clear, but the cloud made no plan",
        "computer_asleep": "host slept during the night",
        "node_offline": f"only {hours(ev.get('dark_s', 0))}h of dark time reported",
        "telescope_unreachable": "telescope unreachable",
        "no_usable_data": (f"observed {hours(ev.get('observing_s', 0))}h, "
                           f"{ev.get('n_measurements', 0)} measurements, none usable"),
        "idle": f"idle {hours(ev.get('idle_s', 0))}h with a plan",
    }[verdict]
    if clues:
        operator += f" [{', '.join(clues)}]"
    return {
        "verdict": verdict,
        "clear_night": counts,
        "success": success,
        "notify_owner": notify,
        "owner_title": title,
        "owner_fix": fix,
        "operator": operator,
        "evidence": ev,
    }


def judge(node: dict, night: str) -> dict:
    return describe(classify(ev := gather(node, night)), ev)


def previous_verdict(node_id: str, night: str) -> str:
    """The verdict stored for the night before `night`, or ''."""
    prev = (datetime.strptime(night, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    row = db.query_one(
        "SELECT summary_json FROM night_summaries WHERE node_id = %s AND night = %s",
        (node_id, prev))
    if not row:
        return ""
    return str((db.loads(row.get("summary_json"), {}) or {})
               .get("verdict", {}).get("verdict", ""))


def reliability(node_id: str, days: int = 30) -> dict:
    """Clear-night success rate: the number the goal is measured by."""
    since = (_now() - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = db.query(
        """SELECT night, summary_json FROM night_summaries
            WHERE node_id = %s AND night >= %s ORDER BY night""",
        (node_id, since))
    verdicts = []
    for r in rows:
        v = (db.loads(r.get("summary_json"), {}) or {}).get("verdict") or {}
        if v.get("verdict"):
            verdicts.append((r["night"], v["verdict"], bool(v.get("clear_night")),
                             bool(v.get("success"))))
    clear = [v for v in verdicts if v[2]]
    good = [v for v in clear if v[3]]
    streak = 0
    for _night, _v, is_clear, ok in reversed(verdicts):
        if not is_clear:
            continue
        if not ok:
            break
        streak += 1
    return {
        "node_id": node_id,
        "days": days,
        "nights_judged": len(verdicts),
        "clear_nights": len(clear),
        "observed_nights": len(good),
        "clear_night_rate": round(len(good) / len(clear), 3) if clear else None,
        "clear_night_streak": streak,
        "recent": [{"night": n, "verdict": v} for n, v, _c, _s in verdicts[-10:]],
    }
