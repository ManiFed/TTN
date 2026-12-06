"""Night verdicts: every lost clear night gets a reason, and the right person
hears about it once.

The Stage 1 goal is one outside node producing usable data on 80% of clear
nights with no help. That is only measurable if clouded and stood-down nights
are kept out of the denominator, and only reachable if each failure says what
to fix.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cloud import live, night_verdict, nights
from src import node_supervisor

HOUR = 3600.0


def ev(**kw) -> dict:
    base = {"night": "2026-12-01", "n_measurements": 0, "n_usable": 0,
            "n_accepted": 0, "opted_out": False, "has_plan": True,
            "reports_state": True, "dark_s": 10 * HOUR, "observing_s": 0.0,
            "clouded_s": 0.0, "idle_s": 10 * HOUR, "events": []}
    base.update(kw)
    return base


class ClassifyTest(unittest.TestCase):
    def test_usable_data_is_success_whatever_else_happened(self):
        self.assertEqual(night_verdict.classify(
            ev(n_usable=3, events=["host_slept"], clouded_s=9 * HOUR)), "observed")

    def test_member_choice_is_not_a_failure(self):
        v = night_verdict.describe(night_verdict.classify(ev(opted_out=True)), ev())
        self.assertEqual(v["verdict"], "stood_down")
        self.assertFalse(v["clear_night"])

    def test_clouds_are_not_a_failure(self):
        e = ev(clouded_s=8 * HOUR, idle_s=2 * HOUR)
        v = night_verdict.describe(night_verdict.classify(e), e)
        self.assertEqual(v["verdict"], "clouded")
        self.assertFalse(v["clear_night"])
        self.assertFalse(v["notify_owner"])

    def test_weather_hold_is_clouded_not_idle(self):
        e = ev(weather_hold=True, dark_s=10 * HOUR, clouded_s=0.0)
        v = night_verdict.describe(night_verdict.classify(e), e)
        self.assertEqual(v["verdict"], "clouded")
        self.assertFalse(v["clear_night"])

    def test_host_sleep_is_named(self):
        self.assertEqual(night_verdict.classify(
            ev(dark_s=0.0, events=["host_slept"])), "computer_asleep")

    def test_no_dark_time_means_offline(self):
        self.assertEqual(night_verdict.classify(ev(dark_s=600.0)), "node_offline")

    def test_old_agent_without_live_state_is_unknown_not_blamed(self):
        e = ev(dark_s=0.0, reports_state=False)
        v = night_verdict.describe(night_verdict.classify(e), e)
        self.assertEqual(v["verdict"], "unknown")
        self.assertFalse(v["clear_night"])

    def test_unreachable_telescope(self):
        self.assertEqual(night_verdict.classify(
            ev(events=["telescope_unreachable"])), "telescope_unreachable")

    def test_observed_but_nothing_usable(self):
        e = ev(observing_s=3 * HOUR, n_measurements=12,
               events=["photometry_failed"])
        v = night_verdict.describe(night_verdict.classify(e), e)
        self.assertEqual(v["verdict"], "no_usable_data")
        self.assertIn("photometry_failed", v["operator"])
        self.assertFalse(v["notify_owner"], "owner can't fix photometry")

    def test_missing_plan_is_our_fault_not_the_owners(self):
        v = night_verdict.describe(night_verdict.classify(ev(has_plan=False)), ev())
        self.assertEqual(v["verdict"], "no_plan")
        self.assertTrue(v["clear_night"])
        self.assertFalse(v["notify_owner"])

    def test_owner_messages_are_plain_language(self):
        for verdict in ("computer_asleep", "node_offline", "telescope_unreachable"):
            v = night_verdict.describe(verdict, ev())
            self.assertTrue(v["notify_owner"])
            for jargon in ("ALPACA", "heartbeat", "node_id", "SMB"):
                self.assertNotIn(jargon, v["owner_fix"])


class ReliabilityTest(unittest.TestCase):
    def test_rate_counts_only_clear_nights(self):
        def row(night, verdict):
            clear, ok = night_verdict._META[verdict][:2]
            return {"night": night, "summary_json": json.dumps(
                {"verdict": {"verdict": verdict, "clear_night": clear,
                             "success": ok}})}

        rows = [row("2026-11-01", "observed"), row("2026-11-02", "clouded"),
                row("2026-11-03", "node_offline"), row("2026-11-04", "observed"),
                row("2026-11-05", "stood_down"), row("2026-11-06", "observed")]
        with patch.object(night_verdict.db, "query", return_value=rows):
            rel = night_verdict.reliability("node_1")
        self.assertEqual(rel["clear_nights"], 4)
        self.assertEqual(rel["observed_nights"], 3)
        self.assertEqual(rel["clear_night_rate"], 0.75)
        self.assertEqual(rel["clear_night_streak"], 2)


class _Db:
    """Minimal fake for nights.generate_pending_summaries."""

    def __init__(self, node):
        self.node = node
        self.summaries = {}
        self.executed = []

    def query(self, sql, params=()):
        if "FROM nodes" in sql:
            return [self.node]
        if "FROM node_members" in sql:
            return [{"user_id": "u1", "push_token": "", "notification_push": 0}]
        return []

    def query_one(self, sql, params=()):
        if "FROM night_summaries" in sql:
            return {"id": 1} if tuple(params) in self.summaries else None
        if "FROM nodes" in sql:
            return {"utc_offset_hours": self.node["utc_offset_hours"]}
        return None

    def execute(self, sql, params=()):
        self.executed.append((sql, params))
        if "INSERT INTO night_summaries" in sql:
            self.summaries[(params[0], params[1])] = json.loads(params[5])

    def notifications(self):
        return [json.loads(p[2]) for s, p in self.executed
                if "INSERT INTO notifications" in s]


class PendingSummariesWithVerdictTest(unittest.TestCase):
    NODE = {"node_id": "node_1", "utc_offset_hours": -5, "status": "active",
            "city": "Larchmont"}

    def run_night(self, fake, verdict, previous, day=4):
        now = datetime(2026, 12, day, 15, 0, tzinfo=timezone.utc)  # 10:00 local
        v = night_verdict.describe(verdict, ev())
        with patch.object(nights, "db", fake), \
             patch.object(night_verdict, "judge", return_value=v), \
             patch.object(night_verdict, "previous_verdict", return_value=previous), \
             patch("cloud.ops_alerts.send") as send:
            n = nights.generate_pending_summaries({}, now=now)
        return n, send

    def test_failure_tells_owner_and_operator_with_the_reason(self):
        fake = _Db(self.NODE)
        n, send = self.run_night(fake, "telescope_unreachable", previous="observed")
        self.assertEqual(n, 1)
        note = fake.notifications()[0]
        self.assertEqual(note["verdict"], "telescope_unreachable")
        self.assertIn("Seestar", note["message"])
        self.assertIn("telescope_unreachable", send.call_args.args[0])
        stored = fake.summaries[("node_1", "2026-12-03")]
        self.assertEqual(stored["verdict"]["verdict"], "telescope_unreachable")

    def test_repeat_failure_is_not_re_announced(self):
        fake = _Db(self.NODE)
        _n, send = self.run_night(fake, "node_offline", previous="node_offline")
        self.assertEqual(fake.notifications(), [])
        send.assert_not_called()
        self.assertIn(("node_1", "2026-12-03"), fake.summaries, "still recorded")

    def test_clouded_night_is_recorded_silently(self):
        fake = _Db(self.NODE)
        _n, send = self.run_night(fake, "clouded", previous="observed")
        self.assertEqual(fake.notifications(), [])
        send.assert_not_called()
        self.assertEqual(
            fake.summaries[("node_1", "2026-12-03")]["receipt"]["title"], "Clouded out")

    def test_recovery_is_announced_to_operator(self):
        fake = _Db(self.NODE)
        _n, send = self.run_night(fake, "observed", previous="node_offline")
        self.assertIn("observed again", send.call_args.args[0])

    def test_only_nodes_that_really_ran_are_judged(self):
        fake = _Db(self.NODE)
        seen = []
        orig = fake.query
        fake.query = lambda sql, params=(): (seen.append(sql), orig(sql, params))[1]
        self.run_night(fake, "observed", previous="")
        nodes_sql = next(s for s in seen if "FROM nodes" in s)
        self.assertIn("first_heartbeat_at", nodes_sql)


class EnrollmentTest(unittest.TestCase):
    def test_night_before_first_check_in_is_not_judged(self):
        node = {"utc_offset_hours": -5,
                "first_heartbeat_at": "2026-12-04T15:00:00+00:00"}
        # Night of 12-03 began 23:00 UTC on 12-03, before the install.
        self.assertTrue(nights._enrolled_after_night_began(node, "2026-12-03"))
        self.assertFalse(nights._enrolled_after_night_began(node, "2026-12-04"))

    def test_missing_first_check_in_does_not_hide_the_night(self):
        self.assertFalse(nights._enrolled_after_night_began({}, "2026-12-03"))


class WatchLiveTest(unittest.TestCase):
    def fake(self, minutes_silent, already=False):
        now = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
        row = {"node_id": "node_1", "heartbeat_s": 60, "target_name": "SS Cyg",
               "city": "", "utc_offset_hours": -5,
               "updated_at": (now - timedelta(minutes=minutes_silent)).isoformat()}

        class F:
            executed = []

            def query(self, sql, params=()):
                return [row]

            def query_one(self, sql, params=()):
                return {"x": 1} if already else None

        return F(), now

    def run_watch(self, minutes, already=False):
        fake, now = self.fake(minutes, already)
        with patch.object(nights, "db", fake), \
             patch("cloud.incidents.log") as log, \
             patch("cloud.ops_alerts.send") as send:
            n = nights.watch_live({}, now=now)
        return n, log, send

    def test_silence_mid_night_alerts_once_with_incident(self):
        n, log, send = self.run_watch(45)
        self.assertEqual(n, 1)
        self.assertEqual(log.call_args.kwargs["idempotency_key"],
                         "silent_at_night:2026-12-03")
        self.assertIn("SS Cyg", send.call_args.args[0])

    def test_short_gap_is_ignored(self):
        self.assertEqual(self.run_watch(5)[0], 0)

    def test_already_alerted_tonight(self):
        self.assertEqual(self.run_watch(45, already=True)[0], 0)


class NightKeyTest(unittest.TestCase):
    def test_small_hours_belong_to_previous_evening(self):
        # 03:00 UTC = 22:00 the previous evening in New York.
        t = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(live.night_key(-5, t), "2026-12-03")
        # 23:00 UTC in Berlin is 00:00 local: still the evening of Dec 4.
        t = datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(live.night_key(1, t), "2026-12-04")
        # ...and so is 05:00 UTC the next morning.
        t = datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(live.night_key(1, t), "2026-12-04")

    def test_no_offset_keeps_utc_date(self):
        t = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
        self.assertEqual(live.night_key(None, t), "2026-12-04")


class SupervisorOutageTest(unittest.TestCase):
    def make(self, connected, dark):
        state = {"connected": connected, "dark": dark}
        sup = node_supervisor.NodeSupervisor(
            load_config=lambda: {"alpaca": {"default_server": {
                "address": "192.168.1.50", "port": 32323}}},
            devices_connected=lambda: state["connected"],
            connect_default=lambda h, p: False,
            watcher_ok=lambda: True, restart_watcher=lambda: True,
            is_dark=lambda: state["dark"])
        return sup, state

    def events(self, sup, times):
        with patch.object(node_supervisor.telemetry, "event") as event:
            for t in times:
                sup._track_outage(t)
        return [c.args[0] for c in event.call_args_list], event

    def test_long_outage_after_dark_reported_once_as_error(self):
        sup, _ = self.make(connected=False, dark=True)
        names, event = self.events(sup, [0, 600, 1300, 2000, 5000])
        self.assertEqual(names, ["telescope_unreachable"])
        self.assertEqual(event.call_args.kwargs["severity"], "error")

    def test_daytime_outage_is_normal(self):
        sup, _ = self.make(connected=False, dark=False)
        self.assertEqual(self.events(sup, [0, 3000, 9000])[0], [])

    def test_recovery_is_noted(self):
        sup, state = self.make(connected=False, dark=True)
        self.events(sup, [0, 1300])
        state["connected"] = True
        names, _ = self.events(sup, [1400])
        self.assertEqual(names, ["telescope_reachable_again"])


if __name__ == "__main__":
    unittest.main()


class OpsAlertsTest(unittest.TestCase):
    def test_unconfigured_only_logs(self):
        from cloud import ops_alerts
        with patch.dict("os.environ", {"OPS_ALERT_WEBHOOK_URL": ""}), \
             patch.object(ops_alerts.requests, "post") as post:
            self.assertFalse(ops_alerts.send("hello", {}))
        post.assert_not_called()

    def test_plain_http_webhook_is_refused(self):
        from cloud import ops_alerts
        with patch.dict("os.environ", {"OPS_ALERT_WEBHOOK_URL": "http://x.test/h"}):
            self.assertEqual(ops_alerts.webhook_url(), "")

    def test_posts_discord_and_slack_shapes(self):
        from cloud import ops_alerts
        with patch.dict("os.environ", {"OPS_ALERT_WEBHOOK_URL": "https://x.test/h"}), \
             patch.object(ops_alerts.requests, "post") as post:
            post.return_value.status_code = 204
            self.assertTrue(ops_alerts.send("node down", wait=True))
        self.assertEqual(post.call_args.kwargs["json"],
                         {"content": "node down", "text": "node down"})


class OwnerEmailTest(unittest.TestCase):
    NODE = PendingSummariesWithVerdictTest.NODE

    def run_with_member(self, member, verdict="telescope_unreachable"):
        fake = _Db(self.NODE)
        orig = fake.query
        fake.query = lambda sql, params=(): (
            [member] if "FROM node_members" in sql else orig(sql, params))
        now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
        v = night_verdict.describe(verdict, ev())
        with patch.object(nights, "db", fake), \
             patch.object(night_verdict, "judge", return_value=v), \
             patch.object(night_verdict, "previous_verdict", return_value="observed"), \
             patch("cloud.ops_alerts.send"), \
             patch("cloud.mailer.send") as send:
            nights.generate_pending_summaries({}, now=now)
        return send

    def test_owner_fixable_failure_is_emailed_with_the_fix(self):
        send = self.run_with_member({"user_id": "u1", "email": "pat@example.com",
                                     "notification_email": 1})
        to, subject, body = send.call_args.args
        self.assertEqual(to, "pat@example.com")
        self.assertIn("couldn't reach your telescope", subject)
        self.assertIn("Settings, then Restart", body)

    def test_opted_out_member_gets_no_email(self):
        send = self.run_with_member({"user_id": "u1", "email": "pat@example.com",
                                     "notification_email": 0})
        send.assert_not_called()

    def test_team_side_failures_are_not_emailed(self):
        send = self.run_with_member({"user_id": "u1", "email": "pat@example.com",
                                     "notification_email": 1}, verdict="no_usable_data")
        send.assert_not_called()


class MailerTest(unittest.TestCase):
    def test_guest_and_junk_addresses_are_never_emailed(self):
        from cloud import mailer
        self.assertFalse(mailer.deliverable("guest_abc@telescopenet.invalid"))
        self.assertFalse(mailer.deliverable("nobody"))
        self.assertTrue(mailer.deliverable("pat@example.com"))

    def test_unconfigured_sends_nothing(self):
        from cloud import mailer
        with patch.dict("os.environ", {"SMTP_HOST": "", "MAIL_FROM": ""}), \
             patch.object(mailer.smtplib, "SMTP") as smtp:
            self.assertFalse(mailer.send("pat@example.com", "s", "b", wait=True))
        smtp.assert_not_called()

    def test_starttls_login_and_footer(self):
        from cloud import mailer
        env = {"SMTP_HOST": "smtp.example.com", "SMTP_PORT": "587",
               "SMTP_USERNAME": "u", "SMTP_PASSWORD": "p",
               "MAIL_FROM": "Telescope Net <hello@example.com>"}
        with patch.dict("os.environ", env), \
             patch.object(mailer.smtplib, "SMTP") as smtp:
            self.assertTrue(mailer.send("pat@example.com", "Subj", "Body", wait=True))
        server = smtp.return_value
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("u", "p")
        msg = server.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "pat@example.com")
        self.assertIn("turn off Telescope Net email", msg.get_content())
