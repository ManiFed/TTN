"""Pre-dusk readiness: warn the owner while the night can still be saved."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cloud import nightly, readiness

# Larchmont, NY. On 2026-12-04 the sun reaches -18° at about 22:55 UTC.
LAT, LON = 40.93, -73.75


def find_dusk(day=4) -> datetime:
    """First minute the sun is below -18° on the evening of `day` (UTC)."""
    t = datetime(2026, 12, day, 20, 0, tzinfo=timezone.utc)
    from alpaca.safety_manager import _solar_elevation
    while _solar_elevation(LAT, LON, t.timestamp()) >= -18.0:
        t += timedelta(minutes=1)
    return t


class PreDuskWindowTest(unittest.TestCase):
    def test_window_is_the_lead_time_before_dark(self):
        dusk = find_dusk()
        self.assertTrue(readiness.is_pre_dusk(LAT, LON, -18.0, dusk - timedelta(minutes=30)))
        self.assertFalse(readiness.is_pre_dusk(LAT, LON, -18.0, dusk - timedelta(hours=2)))
        self.assertFalse(readiness.is_pre_dusk(LAT, LON, -18.0, dusk + timedelta(minutes=10)))
        # Dawn is not dusk: the sun is rising, never pre-dusk.
        self.assertFalse(readiness.is_pre_dusk(
            LAT, LON, -18.0, datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc)))


class DiagnoseTest(unittest.TestCase):
    NOW = datetime(2026, 12, 4, 22, 30, tzinfo=timezone.utc)

    def node(self, minutes_ago=1):
        return {"last_heartbeat": (self.NOW - timedelta(minutes=minutes_ago)).isoformat()}

    def test_silent_computer_trumps_everything(self):
        self.assertEqual(readiness.diagnose(self.node(40), {"telescope_connected": False},
                                            self.NOW), ["computer_offline"])

    def test_owner_fixable_problems(self):
        cond = {"telescope_connected": False, "auto_run_plans": False,
                "commissioning": {"checks": {"free_disk": {"ok": False}}}}
        self.assertEqual(readiness.diagnose(self.node(), cond, self.NOW),
                         ["telescope_off", "auto_run_off", "disk_full"])

    def test_ready_node_has_no_problems(self):
        cond = {"telescope_connected": True, "auto_run_plans": True}
        self.assertEqual(readiness.diagnose(self.node(), cond, self.NOW), [])

    def test_owner_text_is_plain(self):
        for title, body in readiness._PROBLEMS.values():
            for jargon in ("ALPACA", "heartbeat", "auto_run_plans", "node_id"):
                self.assertNotIn(jargon, title + body)


class _Db:
    def __init__(self, node, members):
        self.node, self.members = node, members
        self.incidents = set()
        self.executed = []

    @staticmethod
    def loads(text, default=None):
        return json.loads(text) if text else default

    def query(self, sql, params=()):
        if "FROM nodes" in sql:
            return [self.node]
        if "FROM node_members" in sql:
            return self.members
        return []

    def query_one(self, sql, params=()):
        if "reliability_incidents" in sql:
            return {"x": 1} if tuple(params) in self.incidents else None
        return None

    def execute(self, sql, params=()):
        self.executed.append((sql, params))


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.now = find_dusk() - timedelta(minutes=30)
        self.node = {
            "node_id": "node_1", "city": "Larchmont", "latitude": LAT,
            "longitude": LON, "utc_offset_hours": -5, "status": "active",
            "last_heartbeat": (self.now - timedelta(minutes=1)).isoformat(),
            "last_conditions": json.dumps({"telescope_connected": False,
                                           "auto_run_plans": True}),
        }
        self.members = [{"user_id": "u1", "email": "pat@example.com",
                         "notification_email": 1}]

    def run_check(self, fake, opted_out=()):
        logged = []

        def log(nid, kind, **kw):
            logged.append((nid, kind, kw))
            fake.incidents.add((nid, kw["idempotency_key"]))

        with patch.object(readiness, "db", fake), \
             patch.object(nightly, "_now", return_value=self.now), \
             patch("cloud.registry.opted_out_nights", return_value=set(opted_out)), \
             patch("cloud.incidents.log", side_effect=log), \
             patch("cloud.mailer.send") as mail, \
             patch("cloud.ops_alerts.send") as ops:
            n = readiness.check({}, now=self.now)
        return n, logged, mail, ops

    def test_unready_node_warns_owner_and_operator_once(self):
        fake = _Db(self.node, self.members)
        n, logged, mail, ops = self.run_check(fake)
        self.assertEqual(n, 1)
        self.assertEqual(logged[0][1], "not_ready_before_dark")
        self.assertEqual(logged[0][2]["idempotency_key"], "readiness:2026-12-04")
        to, subject, body = mail.call_args.args
        self.assertEqual(to, "pat@example.com")
        self.assertIn("Seestar", subject)
        self.assertIn("telescope_off", ops.call_args.args[0])
        # Ten minutes later: same night, no repeat.
        self.now += timedelta(minutes=10)
        n2, _, mail2, _ = self.run_check(fake)
        self.assertEqual(n2, 0)
        mail2.assert_not_called()

    def test_ended_vacation_with_stale_status_is_still_checked(self):
        self.node.update(status="vacation", vacation_from="2020-01-01",
                         vacation_until="2020-02-01")
        n, _, mail, _ = self.run_check(_Db(self.node, self.members))
        self.assertEqual(n, 1)
        mail.assert_called_once()

    def test_current_vacation_is_left_alone(self):
        self.node.update(status="vacation", vacation_from="2020-01-01",
                         vacation_until="2099-01-01")
        n, _, mail, _ = self.run_check(_Db(self.node, self.members))
        self.assertEqual(n, 0)
        mail.assert_not_called()

    def test_stood_down_night_is_left_alone(self):
        fake = _Db(self.node, self.members)
        n, _, mail, _ = self.run_check(fake, opted_out={"2026-12-04"})
        self.assertEqual(n, 0)
        mail.assert_not_called()

    def test_ready_node_is_quiet(self):
        self.node["last_conditions"] = json.dumps({"telescope_connected": True,
                                                   "auto_run_plans": True})
        n, _, mail, ops = self.run_check(_Db(self.node, self.members))
        self.assertEqual(n, 0)
        mail.assert_not_called()
        ops.assert_not_called()

    def test_midday_is_not_checked(self):
        self.now = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)
        self.node["last_heartbeat"] = (self.now - timedelta(minutes=1)).isoformat()
        n, _, _, _ = self.run_check(_Db(self.node, self.members))
        self.assertEqual(n, 0)

    def test_opted_out_email_member_still_gets_in_app_notice(self):
        self.members[0]["notification_email"] = 0
        fake = _Db(self.node, self.members)
        _, _, mail, _ = self.run_check(fake)
        mail.assert_not_called()
        self.assertTrue(any("INSERT INTO notifications" in s for s, _ in fake.executed))



class LiveIncidentTest(unittest.TestCase):
    """The Seestar drops off mid-night: tell the owner then, not next morning."""

    def setUp(self):
        self.now = find_dusk() + timedelta(hours=2)
        self.node = {"node_id": "node_1", "city": "Larchmont", "latitude": LAT,
                     "longitude": LON, "utc_offset_hours": -5, "last_conditions": "{}"}
        self.members = [{"user_id": "u1", "email": "pat@example.com",
                         "notification_email": 1}]
        self.fake = _Db(self.node, self.members)

    def report(self, kind="telescope_unreachable", opted_out=()):
        fake = self.fake

        def log(nid, k, **kw):
            fake.incidents.add((nid, kw["idempotency_key"]))

        with patch.object(readiness, "db", fake), \
             patch.object(nightly, "_now", return_value=self.now), \
             patch("cloud.registry.opted_out_nights", return_value=set(opted_out)), \
             patch("cloud.incidents.log", side_effect=log), \
             patch("cloud.mailer.send") as mail, \
             patch("cloud.ops_alerts.send") as ops:
            told = readiness.on_node_incident(self.node, kind, {}, now=self.now)
        return told, mail, ops

    def test_dropout_at_night_tells_owner_once(self):
        told, mail, ops = self.report()
        self.assertTrue(told)
        self.assertIn("dropped off", mail.call_args.args[1])
        self.assertIn("telescope_unreachable", ops.call_args.args[0])
        self.now += timedelta(hours=1)
        told2, mail2, _ = self.report()
        self.assertFalse(told2)
        mail2.assert_not_called()

    def test_stale_queued_incident_is_not_alerted(self):
        with patch.object(readiness, "db", self.fake), \
             patch("cloud.mailer.send") as mail:
            told = readiness.on_node_incident(
                self.node, "telescope_unreachable", {}, now=self.now,
                occurred_at=self.now - timedelta(hours=20))
        self.assertFalse(told)
        mail.assert_not_called()

    def test_sleeping_node_is_not_alerted(self):
        self.node["status"] = "sleeping"
        told, mail, _ = self.report()
        self.assertFalse(told)
        mail.assert_not_called()

    def test_alert_bookkeeping_has_no_scheduler_penalty(self):
        from cloud import incidents
        self.assertEqual(
            incidents.classify("owner_told_live")["attribution"], "system")

    def test_sleep_is_a_separate_problem(self):
        self.report()
        told, mail, _ = self.report("host_slept")
        self.assertTrue(told)
        self.assertIn("sleep", mail.call_args.args[1])

    def test_daytime_and_routine_incidents_stay_quiet(self):
        self.assertFalse(self.report("slew_failed")[0])
        self.now = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)
        told, mail, _ = self.report()
        self.assertFalse(told)
        mail.assert_not_called()

    def test_stood_down_night_stays_quiet(self):
        self.assertFalse(self.report(opted_out={"2026-12-04"})[0])


if __name__ == "__main__":
    unittest.main()


class EventTimeTest(unittest.TestCase):
    def test_uses_event_unix_time_and_falls_back(self):
        from src.cloud_communicator import _event_time
        self.assertEqual(_event_time({"unix": 1700000000.0}).timestamp(), 1700000000.0)
        self.assertLess((datetime.now(timezone.utc) - _event_time({})).total_seconds(), 5)
        self.assertLess((datetime.now(timezone.utc) - _event_time({"unix": "x"})).total_seconds(), 5)
