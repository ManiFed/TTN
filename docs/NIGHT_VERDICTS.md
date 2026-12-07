# Night verdicts and operator alerts

The Stage 1 goal: one node, run by someone outside the team, producing usable
data on at least 80% of clear nights for 30 nights, with no help. This is how
the network measures that and finds out why a night was lost.

## Verdicts

Every morning after a node's local night (hourly job, `cloud/nights.py`), the
cloud gives each node that has really run in the last 30 days one verdict
(`cloud/night_verdict.py`), stored in that night's `night_summaries` row:

| Verdict | Clear night? | Owner told? | Meaning |
|---|---|---|---|
| `observed` | yes, success | morning summary | at least one good or acceptable measurement |
| `stood_down` | no | no | member declined, stood down, or on vacation |
| `clouded` | no | no | most of the dark time was reported clouded |
| `unknown` | no | no | old agent that sends no live state |
| `computer_asleep` | yes | yes | the host computer slept |
| `node_offline` | yes | yes | less than 30 min of dark time reported |
| `telescope_unreachable` | yes | yes | agent ran but couldn't reach the Seestar |
| `no_usable_data` | yes | no | it observed, but no measurement passed quality |
| `no_plan` | yes | no | online and clear, but the cloud made no plan |
| `idle` | yes | no | online with a plan, but didn't observe |

Owners hear about a failure once, when the verdict changes, in plain language
with the fix. Failures only the team can fix (`no_usable_data`, `no_plan`,
`idle`) go to the operator, not the owner.

`GET /api/v1/admin/reliability?days=30` (admin key) returns each node's
clear-night rate and current streak of observed clear nights.

## Operator alerts

Set `OPS_ALERT_WEBHOOK_URL` on the cloud service to a Discord or Slack incoming
webhook (https only). Without it, alerts only go to the server log. Alerts:

- 🟠 a node went silent for 30 min or more during its night (every 10 min check,
  once per node per night, recorded as a `silent_at_night` incident)
- 🔴 a node lost a clear night, with the verdict and evidence (once per change)
- 🟢 a node observed again after a lost night

## Owner email

Verdicts the owner can fix themselves (`computer_asleep`, `node_offline`,
`telescope_unreachable`) are emailed to the node's members, once per change,
with the fix in plain language. The member app that carried push is retired,
so email is the channel a volunteer actually sees.

Set these on the cloud service (any SMTP provider works):

| Variable | Example |
|---|---|
| `SMTP_HOST` | `smtp.resend.com` |
| `SMTP_PORT` | `587` (STARTTLS) or `465` (TLS) |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | provider credentials |
| `MAIL_FROM` | `The Telescope Net <nights@telescopenet.org>` |

Unconfigured, no email is sent. Members who turned off
`notification_email` are skipped, and so are guest accounts.

## Before dark: the readiness check

The verdict explains a lost night the next morning. Most of the causes an
owner can fix (Seestar off, computer off, automatic observing off, disk full)
are already visible in the heartbeat, so `cloud/readiness.py` checks each node
about 45 minutes before its darkness threshold (sun below `dawn_threshold`,
default -18°). It runs every 10 minutes as part of the `night-watch` loop.

If the node isn't ready, the owner gets an in-app notification and an email
with the most basic problem and its fix, while there is still time to save
the night. The operator gets a 🟡 alert. Each node is checked once per night:
the warning is recorded as a `not_ready_before_dark` incident with key
`readiness:{night}`, so a restart never sends it twice. Nights the member
stood down are skipped.

## During the night: live owner alerts

Some problems only start after dark. When the node reports
`telescope_unreachable` (the Seestar stopped answering for 20 minutes) or
`host_slept` (the computer fell asleep), `readiness.on_node_incident` tells
the owner right away, in-app and by email, with the fix. Most nights can
still be saved after either one. The operator gets a 🟠 alert.

Each kind is sent at most once per night (key `told:{kind}:{night}`), only
while it's dark at the site, and never on a night the member stood down.
