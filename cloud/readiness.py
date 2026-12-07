"""
Save the night before it is lost.

The morning verdict (cloud/night_verdict.py) explains a lost night after the
fact. Most causes an owner can fix -- Seestar switched off, computer off,
automatic observing turned off, disk full -- are visible from the heartbeat
well before dark. So shortly before each node's night starts, look, and if it
isn't ready, tell the owner while there is still time to fix it.

Once per node per night, recorded as a `not_ready_before_dark` incident so a
restart never repeats it. Members who stood the night down are left alone.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from alpaca.safety_manager import _solar_elevation
from cloud import db

logger = logging.getLogger("cloud.readiness")

#: How long before the node's darkness threshold to look.
LEAD_S = 45 * 60
#: A heartbeat older than this means the computer or agent is not running.
STALE_HEARTBEAT_S = 15 * 60
#: Matches the node's default dawn/dusk threshold (sun below -18°).
DEFAULT_THRESHOLD_DEG = -18.0

_PROBLEMS = {
    "computer_offline": (
        "Your telescope's computer isn't online",
        "It's nearly dark and we can't hear from the computer that runs your "
        "telescope. Switch it on, make sure the Telescope Net app is running "
        "and the internet is working, and it will start observing by itself."),
    "telescope_off": (
        "Your Seestar isn't connected yet",
        "It's nearly dark and your Seestar isn't connected. Switch it on and "
        "make sure it's joined to your home Wi-Fi (Station mode). If its own "
        "app shows it connected but this keeps happening, restart it from the "
        "Seestar app: Settings, then Restart."),
    "auto_run_off": (
        "Automatic observing is turned off",
        "Tonight's plan is ready, but automatic observing is turned off on "
        "your telescope, so it won't start by itself. Ask your AI assistant "
        "to turn automatic observing on for The Telescope Net."),
    "disk_full": (
        "Your telescope's computer is almost out of space",
        "There isn't enough free disk space to save tonight's images. Free up "
        "a few gigabytes (emptying the Trash often does it)."),
    # Mid-night, from the node's own incident reports.
    "telescope_unreachable": (
        "Your Seestar dropped off the network",
        "Your telescope stopped answering partway through tonight. Check that "
        "the Seestar is still on and on your home Wi-Fi. If its own app shows "
        "it connected, restart it from the Seestar app (Settings, then "
        "Restart); the night's observing picks up again by itself."),
    "host_slept": (
        "Your telescope's computer went to sleep",
        "The computer running your telescope fell asleep tonight, which pauses "
        "observing. Keep it plugged in, and open the Telescope Net app once "
        "to turn sleep prevention back on."),
}

#: Node incidents worth waking the owner for while the night can be saved.
LIVE_INCIDENTS = ("telescope_unreachable", "host_slept")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _site(node: dict) -> tuple[float, float]:
    if node.get("portable") and node.get("session_lat") not in (None, 0, 0.0):
        return float(node["session_lat"]), float(node["session_lon"])
    return float(node.get("latitude") or 0.0), float(node.get("longitude") or 0.0)


def _threshold(node: dict, conditions: dict | None = None) -> float:
    if conditions is None:
        conditions = db.loads(node.get("last_conditions"), {}) or {}
    value = conditions.get("dawn_threshold")
    return float(value) if isinstance(value, (int, float)) else DEFAULT_THRESHOLD_DEG


def is_pre_dusk(lat: float, lon: float, threshold_deg: float,
                now: datetime, lead_s: float = LEAD_S) -> bool:
    """Not yet dark, but dark within the lead time."""
    t = now.timestamp()
    return (_solar_elevation(lat, lon, t) >= threshold_deg
            and _solar_elevation(lat, lon, t + lead_s) < threshold_deg)


def diagnose(node: dict, conditions: dict, now: datetime) -> list[str]:
    """Owner-fixable reasons the node won't observe tonight, most basic first."""
    last = _parse(node.get("last_heartbeat"))
    if last is None or (now - last).total_seconds() > STALE_HEARTBEAT_S:
        return ["computer_offline"]
    problems = []
    if conditions.get("telescope_connected") is False:
        problems.append("telescope_off")
    if conditions.get("auto_run_plans") is False:
        problems.append("auto_run_off")
    checks = ((conditions.get("commissioning") or {}).get("checks") or {})
    if (checks.get("free_disk") or {}).get("ok") is False:
        problems.append("disk_full")
    return problems


def _notify_owners(node_id: str, night: str, problem: str) -> int:
    from cloud import mailer

    title, body = _PROBLEMS[problem]
    members = db.query(
        """SELECT nm.user_id, m.notification_email, u.email
             FROM node_members nm
             JOIN members m ON m.user_id = nm.user_id
             LEFT JOIN users u ON u.user_id = nm.user_id
            WHERE nm.node_id = %s""",
        (node_id,))
    payload = json.dumps({"node_id": node_id, "night": night, "title": title,
                          "message": body, "problem": problem})
    for m in members:
        db.execute(
            "INSERT INTO notifications (user_id, type, payload, sent_at)"
            " VALUES (%s,%s,%s,%s)",
            (m["user_id"], "node_not_ready", payload, _now().isoformat()))
        if m.get("notification_email", 1) and m.get("email"):
            mailer.send(m["email"], title, body)
    return len(members)


def check(config: dict | None = None, now: datetime | None = None) -> int:
    """Look at every node about to start its night. Returns warnings sent."""
    from cloud import incidents, nightly, ops_alerts, registry

    now = now or _now()
    since = (now - timedelta(days=30)).isoformat()
    warned = 0
    for node in db.query(
        f"SELECT * FROM nodes WHERE status IN ('active', 'vacation')"
        f" AND {registry.CHECKED_IN_SQL} AND last_heartbeat >= %s", (since,)):
        try:
            # A node that went quiet during a vacation keeps the stored
            # 'vacation' status after it ends; judge by the effective status.
            if registry.effective_status(node) != "active":
                continue
            conditions = db.loads(node.get("last_conditions"), {}) or {}
            threshold = _threshold(node, conditions)
            lat, lon = _site(node)
            if (lat, lon) == (0.0, 0.0) or not is_pre_dusk(lat, lon, threshold, now):
                continue
            nid = node["node_id"]
            night = nightly.tonight_date(node)
            if night in registry.opted_out_nights(nid, node, window_days=2):
                continue
            problems = diagnose(node, conditions, now)
            if not problems:
                continue
            key = f"readiness:{night}"
            if db.query_one(
                "SELECT 1 AS x FROM reliability_incidents"
                " WHERE node_id = %s AND idempotency_key = %s", (nid, key)):
                continue
            incidents.log(nid, "not_ready_before_dark", severity="warning",
                          detail={"night": night, "problems": problems},
                          idempotency_key=key)
            n_members = _notify_owners(nid, night, problems[0])
            name = nid + (f" ({node['city']})" if node.get("city") else "")
            ops_alerts.send(f"🟡 {name} not ready before dark ({night}): "
                            f"{', '.join(problems)}; told {n_members} owner(s).",
                            config)
            warned += 1
        except Exception:
            logger.exception("Readiness check failed for %s", node.get("node_id"))
    return warned


LIVE_MAX_AGE_S = 30 * 60


def on_node_incident(node: dict, incident_type: str,
                     config: dict | None = None, now: datetime | None = None,
                     occurred_at: datetime | None = None) -> bool:
    """Tell the owner now about a problem they can fix tonight.

    Called as the node reports an incident. At most once per kind per night,
    and never for a night the member stood down. Returns True if they were told.
    """
    if incident_type not in LIVE_INCIDENTS:
        return False
    from cloud import incidents, nightly, ops_alerts, registry

    now = now or _now()
    try:
        # A queued report delivered late is history, not tonight's problem.
        if occurred_at is not None and (
                now - occurred_at).total_seconds() > LIVE_MAX_AGE_S:
            return False
        nid = node["node_id"]
        if registry.effective_status(node) != "active":
            return False  # sleeping/vacation: idle on purpose
        lat, lon = _site(node)
        if (lat, lon) == (0.0, 0.0) or _solar_elevation(
                lat, lon, now.timestamp()) >= _threshold(node):
            return False  # daytime: nothing to save, the morning report covers it
        night = nightly.tonight_date(node)
        if night in registry.opted_out_nights(nid, node, window_days=2):
            return False
        key = f"told:{incident_type}:{night}"
        if db.query_one(
            "SELECT 1 AS x FROM reliability_incidents"
            " WHERE node_id = %s AND idempotency_key = %s", (nid, key)):
            return False
        incidents.log(nid, "owner_told_live", severity="info",
                      detail={"night": night, "problem": incident_type},
                      idempotency_key=key)
        n_members = _notify_owners(nid, night, incident_type)
        name = nid + (f" ({node['city']})" if node.get("city") else "")
        ops_alerts.send(f"🟠 {name}: {incident_type} during the night ({night}); "
                        f"told {n_members} owner(s).", config)
        return True
    except Exception:
        logger.exception("Live owner alert failed for %s", node.get("node_id"))
        return False
