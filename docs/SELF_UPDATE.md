# Node agent self-update

A volunteer's node has to pick up fixes without them reinstalling. The
packaged macOS agent updates itself (`src/self_update.py`):

1. Every 6 hours, only when it isn't dark and no schedule is running, it calls
   `GET /api/v1/versions` and compares `latest` with its own
   `CFBundleShortVersionString`.
2. It downloads `TelescopeNetNode-macOS.app.zip` from the latest GitHub release
   and checks it against the published `.sha256`.
3. It unpacks the zip inside its own bundle and checks the new build: the
   version matches, the executable is there, the signing team matches when the
   running app is signed, and `TelescopeNetNode --version` runs.
4. It swaps `Contents` for the new one, keeps the old one as
   `Contents.previous`, and exits. launchd's KeepAlive starts the new version.
5. After 10 minutes up, the update is final and `Contents.previous` is deleted.
   If the new version starts more than 3 times without getting there, it is
   rolled back and that version is never retried.

Every step sends a telemetry event (`update_restarting`, `update_installed`,
`update_failed`, `update_rolled_back`). Failures are errors, so they show up as
cloud incidents. Each heartbeat reports `agent_version`, which
`GET /api/v1/admin/reliability` lists per node.

Requirements:
- `release.yml` publishes the zip and checksum on every release.
- `postinstall.sh` makes `/Applications/TelescopeNetNode.app` owned by the
  member, so no admin password is needed. Nodes installed before this change
  need one reinstall to get it.
- Turn it off per node with `updates: {auto: false}` in `config.yaml`.
- A source checkout reports `dev` and never updates.
