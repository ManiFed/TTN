# The Telescope Net — Node Software & Cloud

**The Telescope Net is the natural language interface for telescope control** —
so you can point it at real research, not a driver, an app, or a config file.
Say "connect my telescope" or "what's the plan tonight" and the network
handles the rest.

That research program is the point. Seestar owners donate their telescope's
nights. The pipeline schedules observations of scientifically valuable targets,
processes the data into calibrated photometry, and submits it to AAVSO under
the contributor's name. Members do real astronomy — no manual intervention
required.

> **The Telescope Net** is an astronomy charity that gives anyone access to real
> telescope time through natural language. Automated software, with AI support,
> schedules variable-star observations, processes photometry, and submits to
> AAVSO on each member's behalf.

The natural-language interface is an MCP server. The Node Agent installer
registers it with Claude Desktop (and ChatGPT desktop, where present), so a
member drives the telescope by talking to their AI assistant. See
[Chat interface (MCP)](#chat-interface-mcp).

---

## Current status (2026-12-12)

The Node Agent is developed and tested on real hardware at Starfront
Observatories (Rockwood, TX) with a ZWO Seestar S50, driven through Claude
Desktop over MCP. The latest packaged release is
[Node Agent v1.0.177](https://github.com/ManiFed/TTN/releases/tag/v1.0.177).

**In the code today** (merged to `main`):

- **Plate solving Bayer frames.** Seestar frames are saved as the raw colour
  mosaic (`BAYERPAT`). Before an ASTAP solve, isolated hot pixels are replaced
  and a luminance copy is written to a temporary directory; the solved WCS is
  written back into the original FITS and a stale `BS_WCS=pointing` tag is
  cleared (#262, PR #293).
- **Autofocus** measures FWHM on hot-pixel-cleaned Bayer luminance and returns
  the focuser to its starting position after a cancel or a failed sweep.
  `node_focuser_status` and `node_focuser_move` expose the focuser over MCP
  (#292, PR #301).
- **Live stacking** no longer sits silently at 0 frames behind a busy camera:
  it reports `waiting_for_camera` / `waiting_on`, honours stop requests, gives
  up with an error on a held camera or repeated capture failures, and counts
  `frames_failed` with `last_reason`. Autofocus and horizon scans are refused
  while a stack runs (#294, PR #302).
- **Exposure cap.** `node_expose` and `/api/camera/expose` reject a single
  exposure longer than `photometry.max_exposure_s` (default 30 s) with HTTP 400
  (#296, PR #299).
- **Mount sync.** `node_mount_sync` (MCP) and `POST /api/telescope/sync` sync the
  mount to a solved position. Nothing moves; the call needs `confirm`, passes
  the safety gates, and refuses corrections larger than 15° (#297, PR #304).
  Seestar firmware has previously answered sync with ErrorNumber 1279, so this
  still needs checking on real hardware.
- **AAVSO over MCP.** `node_aavso_submit` previews or retries an AAVSO
  submission. It previews by default; a real send needs `dry_run=false` and
  `confirm=true` and still obeys the `aavso` settings in `config.yaml`
  (#295, PR #300).
- **Seestar serial.** When the Alpaca `UniqueID` is blank, discovery and node
  status read the hardware serial from the Seestar's control port (TCP 4700)
  (#298, PR #303).
- **Blank-frame detection** no longer calls trailed stars "no light reaching
  the sensor", and keeps frames with column or row bias bands blank
  (PRs #305, #306).

**Still in active testing / open.** These issues from recent Starfront nights
are open, most with a fix PR awaiting review:

| Issue | Problem | Fix PR |
|---|---|---|
| [#256](https://github.com/ManiFed/TTN/issues/256) | Self-update can leave the installed app missing | [#315](https://github.com/ManiFed/TTN/pull/315), [#322](https://github.com/ManiFed/TTN/pull/322) |
| [#257](https://github.com/ManiFed/TTN/issues/257) | Keychain read of the cloud API key denied on a non-admin launch | [#316](https://github.com/ManiFed/TTN/pull/316), [#322](https://github.com/ManiFed/TTN/pull/322) (no keychain at all) |
| [#258](https://github.com/ManiFed/TTN/issues/258) | Pending tonight decision refuses manual MCP slews | [#309](https://github.com/ManiFed/TTN/pull/309) |
| [#259](https://github.com/ManiFed/TTN/issues/259) | Cloud interrupt plan restarts after `node_schedule_abort` | [#308](https://github.com/ManiFed/TTN/pull/308) |
| [#260](https://github.com/ManiFed/TTN/issues/260) | Stack export named for a target the mount had left | [#310](https://github.com/ManiFed/TTN/pull/310) |
| [#261](https://github.com/ManiFed/TTN/issues/261) | Trailed stars with `tracking: true`; mount clock sync | [#318](https://github.com/ManiFed/TTN/pull/318) |
| [#262](https://github.com/ManiFed/TTN/issues/262) | ASTAP "No solution found!" on star-rich frames (Bayer fix merged, issue still open) | [#314](https://github.com/ManiFed/TTN/pull/314) |
| [#264](https://github.com/ManiFed/TTN/issues/264), [#275](https://github.com/ManiFed/TTN/issues/275) | Auto-centering errors, stalls, and cancel not stopping the slew | [#307](https://github.com/ManiFed/TTN/pull/307) |
| [#266](https://github.com/ManiFed/TTN/issues/266) | Node-to-Seestar read timeouts during stacking | [#312](https://github.com/ManiFed/TTN/pull/312) |
| [#269](https://github.com/ManiFed/TTN/issues/269) | Pointing-based fallback WCS puts apertures on empty sky | [#313](https://github.com/ManiFed/TTN/pull/313) |
| [#272](https://github.com/ManiFed/TTN/issues/272) | `node_expose` returns before the FITS is written | [#311](https://github.com/ManiFed/TTN/pull/311) |

Only macOS is supported for the Node Agent for now.

---

## Chat interface (MCP)

`telescope_mcp/` exposes the network and the local telescope as MCP tools.
There are two servers, because the product has two backends:

| Server | Tools | Who runs it |
|---|---|---|
| `python -m telescope_mcp.local_server` | 149 | the computer attached to a telescope (node agent + cloud) |
| `python -m telescope_mcp.local_server --local` | 75 | standalone: this telescope only, no account, nothing uploaded |
| `python -m telescope_mcp.cloud_server` | 73 | anyone, from anywhere (cloud API only) |

(Counts measured on `main` at the time of writing.) The node server is a
superset of the cloud server: linking a telescope spans both backends, so the
machine that can reach both gets everything.

Node-side tools cover discovery and connection, slewing, exposures, centering,
autofocus and focuser moves, mount sync, live stacking, schedules, photometry
and its queue, AAVSO status and submission, safety, logs, and the control lock
(`node_take_control` / `node_release_control`: one client drives the scope at a
time). Cloud-side tools cover sign-in, member nodes and stats, tonight's
proposal (`tonight_accept`, `tonight_decline`, `stand_down`), light curves,
network status, and admin/fleet-integrity checks.

On a member's Mac there is nothing to set up by hand: the installer runs
`TelescopeNetNode --register-mcp`, which adds the packaged agent (`--mcp`), at
its real installed path, to Claude Desktop's config. `TelescopeNetNode --doctor` checks the chain when the
tools do not appear. Full details, configuration variables and safety rails are
in [telescope_mcp/README.md](telescope_mcp/README.md).

---

## Simulation

The network can be simulated offline as an evolving instrument: synthetic
fleets (5–1,000 nodes), correlated weather, class-specific target physics,
and the production CHORUS solver executed unchanged, compared against
baseline schedulers on identical nights. Deterministic per seed, no DB, no
live APIs.

```bash
python -m sim list                          # scenario library
python -m sim run --scenario beta_5_nodes   # one command, full comparison
python -m pytest tests/test_sim.py          # CI-safe smoke tests
```

See [SIMULATION.md](SIMULATION.md) (model + assumptions + how to run).

A separate simulated Seestar ([sim/observatory/README.md](sim/observatory/README.md))
puts a fake Alpaca Seestar with a simulated sky behind it, so the Node Agent and
MCP can run the whole nightly flow in daytime, with faults switched on at will:

```bash
python -m sim observatory                   # one Seestar on 127.0.0.1:32323
python -m sim rig                           # 1 Seestar + 1 NodeAgent
```

## Beta-node readiness

```bash
make preflight        # read-only node/config/cloud/storage readiness check
make preflight-active # same, but actually authenticates to the cloud, writes
                       # to each runtime dir, and launches the solver binary
                       # — run this before each observing session
make beta-init         # create the C1–C7 real-data capture corpus
make beta-audit        # verify captured FITS checksums and campaign coverage
make validate          # photometry regression suite + synthetic accuracy gates
```

Add a frame with
`python3 scripts/beta_capture.py add C1 frame.fits --node-id node042`.

### Automatic commissioning after signup

When a node receives its cloud credentials, commissioning starts
without another member action. It persists in `data/commissioning.json`,
checks location, disk, plate solving, telescope/camera connectivity and FITS
ingest, and resumes after restarts or temporarily disconnected hardware.
The first ordinary science FITS adds checksum-pinned timing, WCS, image-shape,
and detector-range evidence. Progress appears in the local web UI and travels
in cloud heartbeat conditions for remote support.

Commissioning is deliberately non-invasive: it never slews or exposes a
telescope outside the scheduler and safety system. `POST /api/commissioning/restart`
re-runs it after hardware changes.

## Repository Contents

```
TTN/
├── main.py               Dev-mode watchdog (auto-restarts src/dashboard.py)
├── config.yaml           Node configuration (edit before first run)
│
├── src/                  Node Agent source
│   ├── dashboard.py          Flask dashboard + local API (port 5173) + control loop
│   ├── main_service.py       Production entry point (used by installers)
│   ├── photometry.py         Aperture photometry pipeline (solve → comp stars → mag)
│   ├── plate_solve.py        Plate-solve helpers
│   ├── stacking.py           RANSAC live sub-pixel stacking
│   ├── image_watcher.py      Filesystem watcher on the Seestar SMB share
│   ├── seestar_smb.py        Seestar SMB share mounting
│   ├── aavso_submission.py   AAVSO Extended File Format + WebObs upload (node-side)
│   ├── commissioning.py      Automatic post-signup commissioning checks
│   ├── control_lock.py       One client drives the telescope at a time
│   ├── self_update.py        Daylight self-update of the packaged macOS agent
│   ├── cloud_communicator.py Node → Cloud API client (heartbeat, plan, measurements)
│   └── …                     FITS export, setup UI, telemetry, supervisor, etc.
│
├── alpaca/               ALPACA protocol layer
│   ├── client.py         ALPACA HTTP/JSON client
│   ├── discovery.py      UDP discovery; Seestar serial from control port 4700
│   ├── telescope.py      Slew, track, park, sync, RA/Dec query
│   ├── camera.py         Expose, status, FITS export
│   ├── focuser.py        Move, halt, position
│   ├── autofocus.py      V-curve sweep → parabolic minimum
│   ├── filterwheel.py    Filter position management
│   ├── platesolve.py     Plate solve → WCS → closed-loop centering
│   └── safety_manager.py Altitude limits, auto-park, dawn detection
│
├── telescope_mcp/        MCP servers (Claude Desktop / ChatGPT desktop)
│   ├── local_server.py   Node + cloud tools, or --local for standalone
│   ├── cloud_server.py   Cloud API tools (stdio or --http)
│   └── tools/            Tool implementations
│
├── cloud/                Cloud server (PostgreSQL via DATABASE_URL)
│   ├── main.py           Entry point — Flask API + background loops
│   ├── server.py         All API routes (nodes, members, public, admin)
│   ├── db.py             PostgreSQL schema + migration system
│   ├── registry.py       Node registration, auth, heartbeat, performance refresh
│   ├── scheduler.py      Nightly plan generation
│   ├── chorus/           CHORUS scheduler (see CHORUS.md)
│   ├── nightly.py        Tonight accept / decline / stand-down
│   ├── data_pipeline.py  Measurement ingestion, cross-validation, AAVSO batch
│   └── config.yaml       Cloud configuration
│
├── realtime/             Optional separate live event-stream service
├── sim/                  Fleet digital twin + simulated Seestar (sim/observatory)
├── hardware/pod/         TTN Pod v0.2 enclosure design (OpenSCAD, BOM, assembly)
├── website/              Marketing site (tour.html)
├── scripts/              Admin CLI, preflight, validation, MCP registration
├── tests/                Unit, gauntlet, fuzz, validation and MCP tests
│
└── build/                Installer build system
    ├── node_agent.spec   PyInstaller spec
    ├── build.py          Build orchestration
    ├── config.template.yaml  Config template written by installers
    └── macos/            macOS .pkg, launch agent, setup assistant
```

Further reading: [CHORUS.md](CHORUS.md), [LIVE_FLEET.md](LIVE_FLEET.md),
[SCALING.md](SCALING.md), [SIMULATION.md](SIMULATION.md),
[telescope_mcp/README.md](telescope_mcp/README.md),
[website/README.md](website/README.md), and
[hardware/pod/ASSEMBLY.md](hardware/pod/ASSEMBLY.md).

---

## Node Data Model

> The `nodes` table is the single source of truth the scheduler reads when deciding which telescope
> points where. Every column exists for a reason.

### Location (observability)

| Column | Type | Used for |
|--------|------|---------|
| `latitude`, `longitude` | REAL | Night window, altitude curve, airmass, moon angle |
| `elevation` | REAL | Pressure correction for airmass calculation |
| `utc_offset_hours` | REAL | Twilight times in local clock; auto-updated from heartbeat |
| `city`, `country` | TEXT | Display, geographic diversity tracking |
| `light_pollution_mpsas` | REAL | Sky background noise; faint-target magnitude limit adjustment |
| `bortle` | INT | Human-readable sky quality label; auto-fetched on registration |
| `horizon_mask` | JSON `[[alt,az],…]` | Local obstructions — the scheduler won't assign targets behind trees or buildings |

### Hardware: Telescope (capability)

| Column | Type | Used for |
|--------|------|---------|
| `tier` | INT 1–3 | 1=Seestar broadband, 2=Filtered BVRI, 3=Spectroscopy; controls which target classes get assigned |
| `telescope_model` | TEXT | Display; future per-model aperture lookup |
| `aperture_mm` | REAL | Faint magnitude limit, integration time scaling |
| `focal_length_mm`, `fov_deg`, `pixel_scale_arcsec` | REAL | Field-of-view matching for targets with extended structure |
| `mount_type` | TEXT `alt_az\|equatorial` | Equatorial mounts can take longer sub-frames; alt-az has field rotation |
| `max_exposure_s` | REAL | Sub-frame cap, primarily field-rotation limited for alt-az mounts |
| `mag_bright_limit`, `mag_faint_limit` | REAL | Direct inputs to the `brightness_match()` scorer |
| `min_altitude_deg` | REAL | Hard floor — targets below this altitude are never scheduled for this node |

### Hardware: Camera & Filters (photometry quality)

| Column | Type | Used for |
|--------|------|---------|
| `camera_model` | TEXT | Display; future per-camera calibration frames |
| `cooled_camera` | BOOL | TEC cooling lowers read noise → better faint limit; captured but not yet scored |
| `filter_set` | JSON `["CV","B","V","R","I"]` | Multi-band targets require a matching filter; broadband-only Seestars get `["CV"]` |
| `filters` | TEXT | Legacy comma-separated; kept for compatibility with older node agents |

### Hardware: Autonomy (unattended operation reliability)

These four flags determine whether a node can run an entire night without human
intervention.

| Column | Why it matters for the scheduler |
|--------|----------------------------------|
| `has_dew_heater` | Prevents lens fogging in humid conditions. Without one, a node fails silently — images blur, plate-solving fails, the whole night is wasted with no measurement data. |
| `has_power_mgmt` | Smart power box lets the node agent remotely cycle a hung Seestar. Without it, a crashed scope means a missed assignment with no recovery until a human intervenes. |
| `has_enclosure` | Dome or minidome — the node can observe through light rain, wind, and heavy dew. Dramatically improves `clear_nights_30d` which feeds the reliability score. |
| `has_ups` | Brief power cuts don't kill the night. Especially relevant for nodes in regions with unstable grid power — protects both `clear_nights_30d` and `aavso_acceptance_rate`. |

### Scheduler Hints (operator-provided)

| Column | Example |
|--------|---------|
| `scheduling_notes` | `"south horizon blocked past az 195"`, `"WiFi drops after midnight"`, `"struggles above airmass 2.5"` — free text surfaced to the scheduler and admin |
| `preferred_targets` | `["SN","nova"]` — scheduler gives this node a soft preference for these target types when scores are close |

### Performance Metrics (recomputed nightly)

These columns are **never set by the node agent**. The nightly maintenance loop calls
`registry.refresh_all_performance()` which recomputes them from the `measurements`
table. They represent ground truth — what a node has actually delivered, not what it
claims it can deliver.

| Column | Formula | What it tells the scheduler |
|--------|---------|----------------------------|
| `total_observations` | `COUNT(*)` in measurements | Activity level; nodes with < 10 observations stay at neutral 0.50 reliability |
| `aavso_accepted` | `SUM(aavso_submitted = 1)` | How much science has been delivered — the ultimate output metric |
| `aavso_rejected` | Outlier count with good quality flag | How often this node produces data the network can't corroborate |
| `mean_uncertainty` | `AVG(uncertainty)` for non-poor measurements | Typical photometric precision; AAVSO quality ceiling is 0.30 mag |
| `mean_fwhm` | `AVG(fwhm)` for non-poor measurements | Typical image quality / seeing; proxy for focus and atmospheric stability |
| `clear_nights_30d` | `COUNT(DISTINCT date)` in last 30 days | How often the node actually observes; captures weather + hardware reliability combined |
| `outlier_rate` | `outliers / total` | Cross-validation disagreement rate; high values signal that data can't be trusted |

### Reliability Score

`reliability_score` is a composite 0..1 value stored per node. The scheduler applies
a **multiplier** based on `scheduler_trust_score` (reliability reduced by recent
incident penalties, falling back to `reliability_score`):

```
total_score = theoretical_score × (0.5 + 0.5 × trust)
```

| trust | multiplier | meaning |
|-------------|-----------|---------|
| 1.0 | ×1.00 | proven node — no penalty |
| 0.5 | ×0.75 | new or data-sparse node — slight preference for proven peers |
| 0.0 | ×0.50 | persistently poor data — still gets some assignments (floor prevents starvation) |

**Formula** (computed in `cloud/registry.py` → `refresh_node_performance()`):
```
reliability = 0.40 × aavso_acceptance_rate
            + 0.25 × (1 − outlier_rate)
            + 0.20 × observing_rate
            + 0.15 × precision_factor

observing_rate   = clear nights in the last 30 / nights the node was available
                   (nights the member opted out of are removed from the denominator)

precision_factor = max(0, 1 − mean_uncertainty / 0.30)
```

New nodes (< 10 observations) start at **0.50**. The formula is intentionally multi-dimensional: a
node can't inflate its score by gaming one metric — it has to deliver across all four
simultaneously.

---

## Linking a Telescope

> **There are no activation codes.** They were retired in July 2026.
> `POST /api/v1/me/activation-code` and
> `POST /api/v1/admin/activation-codes` still exist only to return a 410 pointing
> at the current flow, and `POST /api/v1/nodes/register` rejects any request that
> carries an `activation_code`.

The retired Flutter member app was removed from the repo in December 2026.
Members now set up a telescope through the one-time
**Telescope Net Setup** assistant the macOS installer opens, and connect and link
it through their AI assistant over MCP (`connect_my_telescope`, or
`member_attach_node` when signed in).

```
Member installs the Node Agent (.pkg); the setup assistant opens
and the MCP server is registered with Claude Desktop
         ↓
Member says "connect my telescope"
         ↓
MCP → discover the telescope over ALPACA, connect the agent
      → POST /api/v1/me/nodes/attach   (signed-in member)
        or reuse this computer's existing node identity
         ↓
Cloud creates the nodes row, generates node_id + api_key,
and links it to the member (node_members)
         ↓
Credentials are installed on the local agent:
      POST http://localhost:5173/api/cloud/credentials
         ↓
Agent saves node_id + api_key and every later call
authenticates with those two headers
```

**Pairing fallback.** If the credentials can't be written directly, the agent
falls back to a pairing token. It prints a short token, shows it on its setup
page at `http://localhost:5173`, and polls
`GET /api/v1/nodes/pair/<token>`; the credentials are pushed to that token with
`POST /api/v1/nodes/pair`. Tokens are short-lived, and failed claims are
rate-limited per IP because the token space is small.

A standalone telescope (`--local`) needs no account: `connect_telescope` finds
and connects it, and nothing is uploaded.

---

## Quick Start — Node Agent (Development)

### Low-cost cloud deployment (small fleets)

The API serves the live event stream at `https://api.thetelescope.net/api/v1/stream`.
For a single telescope, deploy the API with `EMBED_REALTIME=1` (the default),
point the node's `cloud.realtime_url` at the API URL, and then stop or remove
the separate Railway realtime service. Update any already-installed node
configurations before removing that service; old installations may still point
at `https://realtime.thetelescope.net`. The node's regular plan polling remains
available if a stream disconnects. Set `EMBED_REALTIME=0` if using a separate
realtime service for a larger fleet.

The default active heartbeat is 30 seconds (`cloud.heartbeat_fast_interval: 30`).

```bash
# 1. Clone and set up (CI runs Python 3.12)
git clone https://github.com/ManiFed/TTN.git && cd TTN
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# 2. Plate solver (running from source). The packaged installer bundles ASTAP
#    and installs the star catalog on first run. From source, install ASTAP
#    (https://www.hnsky.org/astap.htm) or Astrometry.net (solve-field), and set
#    photometry.solver / astap_path / solve_field_path in config.yaml.
#    Without a solver the pipeline falls back to an approximate pointing WCS.

# 3. Configure (for a dry run, only these are required)
nano config.yaml
#    observatory.latitude / longitude
#    image_watcher.watch_path (Seestar SMB share mount point)
#    cloud.url  (credentials arrive when the telescope is linked)

# 4. Run (dev mode — auto-restarts src/dashboard.py on file changes)
python3 main.py
# Dashboard: http://localhost:5173

# 5. Tests
make test             # unit tests + reliability gauntlet
```

### First-Time Dry Run (no hardware)

Set these in `config.yaml` to test the dashboard without a Seestar, or run the
simulated Seestar (`python -m sim rig`):

```yaml
cloud:
  enabled: false

image_watcher:
  enabled: false

photometry:
  enabled: false

aavso:
  dry_run: true
```

Then `python3 main.py`. Everything in the dashboard works except hardware
control. Object catalog, config editor, logs, and API endpoints are all live.

---

## Quick Start — Cloud Server (Development)

The cloud stores data in PostgreSQL (`DATABASE_URL`).

```bash
pip install -r cloud/requirements.txt
export DATABASE_URL=postgresql://…

# Edit cloud/config.yaml:
#   aavso.observer_code: MXXX
#   server.admin_key

python3 -m cloud.main
# API: http://localhost:8800
# Health check: http://localhost:8800/api/v1/health
```

---

## Marketing Site (`website/tour.html`)

`tour.html` is a standalone, zero-dependency HTML+CSS+JS site that pitches The
Telescope Net and pulls **live data from the cloud API**, rendering gracefully
even when the API is offline.

```bash
# Terminal 1: Cloud API server (provides data)
python3 -m cloud.main        # → http://localhost:8800

# Terminal 2: Website (static file server)
cd website/
python3 -m http.server 4180 --directory .
# → open http://localhost:4180/tour.html
```

See [website/README.md](website/README.md) for details.

---

## First AAVSO Submission — Step by Step

```bash
# 1. Set AAVSO credentials in cloud/config.yaml
#    aavso.observer_code: MXXX
#    aavso.session_cookie: '${AAVSO_SESSION_COOKIE}'   (add this key if missing)
#    then export AAVSO_SESSION_COOKIE=...  (recommended — see below)

# 2. Verify the Extended File Format looks correct (no live POST)
python3 scripts/manage.py check-aavso

# 3. Check that the network has active nodes
python3 scripts/manage.py status

# 4. Trigger alert ingestion (or wait for the hourly background loop)
python3 scripts/manage.py ingest

# 5. Run a night's observations with a connected node

# 6. Preview the AAVSO batch before committing (dry run)
python3 scripts/manage.py batch

# 7. Submit live (calls AAVSO WebObs)
python3 scripts/manage.py submit

# 8. Verify
python3 scripts/manage.py status
```

AAVSO retired WebObs 1.0 on 2025-06-06 and WebObs 2.0 sits behind Auth0. Its
API is read-only (`GET`/`DELETE` on `/v2/api/observations/photometry/`), so a
submission has to go through the same authenticated upload form a person uses.
Sign in to [WebObs 2.0](https://apps.aavso.org/v2/data/submit/photometry/) in a
browser, copy the cookie string from the developer tools, and export it as
`AAVSO_SESSION_COOKIE` (`sessionid=...; csrftoken=...`). The uploader reads the
cookie from `aavso.session_cookie`, which expands `${AAVSO_SESSION_COOKIE}`;
`cloud/config.production.yaml` ships that key, but `cloud/config.yaml` does not,
so add `session_cookie: '${AAVSO_SESSION_COOKIE}'` under `aavso` there.
If an existing `aavso.submit_url` points to the retired
`https://www.aavso.org/apps/webobs/submit/` endpoint, TTN uses WebObs 2.0 instead.

**Where submission happens.** When `cloud.enabled` is true, the cloud owns
AAVSO submission (one network batch under a single OBSCODE) and the node only
saves its Extended-format file locally and uploads the measurement.
`aavso.submit_from_node` defaults to true only for a standalone node with the
cloud off. From chat, `node_aavso` shows submission status and
`node_aavso_submit` previews or retries a point measured in this session.

---

## Admin CLI (`scripts/manage.py`)

```
python3 scripts/manage.py [--config PATH] <command>

status          Node count, measurement queue, AAVSO batch history, config check
ingest          Trigger alert ingestion + scoring + plan regeneration
batch           Dry-run preview of the pending AAVSO batch (does not POST)
submit          Live AAVSO submission (ignores config dry_run setting)
check-aavso     Verify credentials config, print a formatted test observation
nights          Generate/backfill night summaries for all active nodes
candidates      Discovery candidates (--confirm ID confirms one)
```

---

## Building Installers

```bash
pip install pyinstaller

# Auto-detect platform and build installer
python3 build/build.py

# Bundle only (PyInstaller one-file, no OS installer wrapper)
python3 build/build.py --bundle-only

# Outputs:
#   macOS    → dist/TelescopeNetNode-X.Y.Z-macOS.pkg
```

Only macOS is supported for the time being. The Windows (`build/windows/`) and
Linux (`build/linux/`) installer scripts are kept but are not built, released,
or supported. Signing and notarization are described in
[build/macos/SIGNING.md](build/macos/SIGNING.md).

**macOS (.pkg) — no administrator password, ever**

The package installs for the current user only (`<domains enable_currentUserHome="true" enable_localSystem="false"/>`
in `distribution.xml`), so it works on a standard (non-admin) account and Installer never asks for an
admin name and password. Install steps for a member:

1. Download `TelescopeNetNode-X.Y.Z-macOS.pkg` from the latest release and open it.
2. Click **Continue** → **Install**. Installer shows "Install for me only"; there is no password prompt.
3. **Telescope Net Setup** opens and takes you through the rest. Quit and reopen Claude Desktop, then say
   *connect my telescope*.

What it puts where (all inside your home folder):

- App: `~/Applications/TelescopeNetNode.app` (and `~/Applications/Telescope Net Setup.app`, which trashes itself when done)
- Launch agent: `~/Library/LaunchAgents/com.telescopenet.nodeagent.plist` (starts at login), pointing at wherever the app was installed
- Data and config: `~/Library/Application Support/TelescopeNet/NodeAgent/`
- Cloud credentials: `…/NodeAgent/data/credentials.enc` (encrypted, `0600`, folder `0700`). They are **not** kept in the
  macOS keychain, so no "wants to use the System keychain" or "wants to use your confidential information" dialog can
  appear. A key an older release left in the keychain is moved into this file once, silently (keychain dialogs are
  switched off for the process; if macOS refuses, the node says so and you link it again)
- Star catalog: `~/Library/Application Support/TelescopeNet/astap/` (ASTAP is always given this folder with `-d`)
- MCP: registered with Claude Desktop using the app's real path; an existing hand-made Claude Code
  (`~/.claude.json`) `telescope-net` entry is repointed too. The running agent re-checks every five minutes, so the
  configs follow the app if it ever moves

Upgrading from an older system-wide install: the old `/Applications/TelescopeNetNode.app` is removed automatically
when your account may do that without a password (an admin account, with the bundle owned by you). Otherwise it is
left in place, unused (nothing points at it any more), and you can drag it to the Trash whenever convenient. A
pre-July-2026 `/Library/LaunchDaemons` service can only be removed by an administrator (`sudo bash build/macos/uninstall.sh`).

Uninstall (no password): `bash build/macos/uninstall.sh`.

Releases are built by `.github/workflows/release.yml`. The packaged agent updates
itself in daylight when nothing is observing (`src/self_update.py`), checking the
published SHA-256, version, signing team and a `--version` start-up check of the new
bundle. It unpacks into a fresh, uniquely named staging folder inside its own bundle,
swaps `Contents` with a same-directory rename, rolls back automatically if the new
version does not stay up, and only one node process may update at a time. If the app
ever goes missing and its folder is yours to write (`~/Applications`), the agent puts
a verified copy of the latest release back at the same path within ten minutes (#256).

---
## Cloud API Reference

### Node-authenticated (headers: `X-Node-Id` + `X-Api-Key`)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/nodes/register` | First-boot self-registration (no member link). Rejects any `activation_code` with 410 |
| POST | `/api/v1/nodes/heartbeat` | Keepalive with optional conditions JSON |
| GET  | `/api/v1/nodes/me` | Own registry entry (all columns including performance metrics) |
| GET  | `/api/v1/plan` | Tonight's observation plan |
| POST | `/api/v1/measurements` | Upload a photometry result |
| POST | `/api/v1/images` | Upload raw FITS |
| GET  | `/api/v1/interrupts` | High-priority target alerts |

### Member-authenticated (header: `Authorization: Bearer <token>`)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/auth/register` | Create member account |
| POST | `/api/v1/auth/login` | Authenticate; returns bearer token |
| GET  | `/api/v1/me` | Member profile |
| GET  | `/api/v1/me/nodes` | My registered nodes |
| POST | `/api/v1/me/nodes/attach` | Link a telescope to this account; returns `node_id` + `api_key` |
| POST | `/api/v1/me/nodes/<id>` | Claim an existing node by api_key |
| POST | `/api/v1/nodes/pair` | Push credentials to a pairing token the local agent is polling |
| GET  | `/api/v1/me/observations` | Observation history |
| GET  | `/api/v1/me/stats` | Cumulative totals (observations, AAVSO accepted, targets covered) |
| GET  | `/api/v1/me/nights` | Night-by-night summaries |
| GET  | `/api/v1/me/notifications` | Notification inbox |
| POST | `/api/v1/me/notifications/<id>/read` | Mark a notification read |
| PUT  | `/api/v1/me/notifications/prefs` | Update notification preferences |

### Public (no auth required)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/v1/targets` | Active target queue with current composite scores |
| GET | `/api/v1/lightcurves/<name>` | Historical photometry for a named target |
| GET | `/api/v1/network/status` | Live node count, submission totals |
| GET | `/api/v1/health` | Uptime check |

### Admin (header: `X-Admin-Key`)

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/v1/admin/ingest` | Trigger alert ingestion + scoring |
| POST | `/api/v1/admin/replan` | Trigger rescoring + plan regeneration |
| POST | `/api/v1/interrupts` | Broadcast a high-priority target interrupt to nodes |

---

## Photometry Pipeline (`src/photometry.py`)

Runs automatically on each new FITS file when `photometry.enabled: true`.

```
FITS file
  → 1. Ensure WCS         (check header; plate solve if absent or force_plate_solve;
                           Bayer mosaics are solved from a hot-pixel-cleaned luminance copy)
  → 2. Locate target      (world_to_pixel; reject if too close to edge)
  → 3. Estimate FWHM      (star detection + second-moment Gaussian stamps)
  → 4. Comparison stars   (photometry.comparison_catalogs: AAVSO VSP, APASS, Gaia DR3)
  → 5. Aperture photometry (circular aperture + sigma-clipped annulus background;
                           Bayer frames measured on luminance)
  → 6. Differential photometry (weighted zero-point ensemble; Poisson + ZP scatter)
  → 7. Ancillary data     (BJD_TDB at mid-exposure, airmass from Alt/Az or header)
  → 8. Quality flag       (good / acceptable / poor based on SNR, uncertainty, comp stars)
  → result dict
```

**Output:**
```python
{
    "target_name":      "SS Cyg",
    "bjd":              2460500.123456,
    "magnitude":        12.341,
    "uncertainty":      0.031,
    "filter":           "CV",
    "airmass":          1.24,
    "fwhm":             3.8,
    "snr":              52.0,
    "comparison_stars": 9,
    "quality_flag":     "good",
    "node_id":          "node_001",
    "zero_point":       22.413,
    "zp_scatter":       0.028,
    "fits_file":        "seestar_image.fits",
}
```

---

## Architecture Overview

```
AI assistant (Claude Desktop / ChatGPT desktop)
  │  MCP (stdio)
  ▼
telescope_mcp.local_server ── HTTP ──► src/dashboard.py (Flask, 127.0.0.1:5173)
  │  cloud tools                          │
  ▼                                       ├─ SafetyManager (daemon thread)
api.thetelescope.net                      │   heartbeat monitor, reconnect, dawn parking
                                          ├─ ImageWatcher → photometry pipeline
                                          ├─ Photometry → AAVSO (node or cloud)
                                          ├─ CloudCommunicator → cloud API
                                          └─ AlpacaClient (HTTP/JSON)
                                               Telescope, Camera, Focuser, FilterWheel

cloud/ (Flask, port 8800, PostgreSQL)
  ├─ Background loops: alert ingest, scoring, replan, AAVSO batch, maintenance
  ├─ CHORUS scheduler / nightly accept–decline–stand-down
  └─ nodes table — the scheduler's view of each telescope
```

---

## Configuration Reference (`config.yaml`)

The checked-in `config.yaml` is the Starfront test node's configuration;
`build/config.template.yaml` is what installers write.

### Cloud

```yaml
cloud:
  enabled: true
  url: https://api.thetelescope.net
  # node_id / api_key are written when the telescope is linked.
  # There is no activation code — do not add one.
  auto_run_plans: true     # automatically execute observation plans from the cloud
  heartbeat_fast_interval: 30
```

### Photometry

```yaml
photometry:
  enabled: true
  solver: astap            # astap | astrometry (code default: astap)
  astap_path: "astap"
  solve_field_path: /opt/homebrew/bin/solve-field
  force_plate_solve: true
  comparison_catalogs: [aavso, apass, gaia]
  max_exposure_s: 30       # single exposures longer than this are rejected
  filter_name: "CV"
  min_comparison_stars: 3
  max_uncertainty: 0.3
```

### AAVSO

```yaml
aavso:
  observer_code: ""        # AAVSO OBSCODE  ← required
  username: ""             # or AAVSO_USERNAME / AAVSO_PASSWORD
  password: ""
  session_cookie: ""       # or AAVSO_SESSION_COOKIE (WebObs 2.0)
  audit_dir: "aavso_submissions"
  submit_from_node: false  # default: true only when the cloud is off
  submit_poor_quality: false
  chart_id: ""
```

### Observatory

```yaml
observatory:
  name: ""
  latitude: ~              # decimal degrees N
  longitude: ~             # decimal degrees E (negative = West)
  elevation: 0.0           # metres
  telescope: "ZWO Seestar S50"
  instrument: "ZWO Seestar S50 IMX462"
  observer: ""
```

### Safety

```yaml
safety:
  enabled: true
  disconnect_timeout: 600
  heartbeat_interval: 30
  reconnect_attempts: 3
  reconnect_delay: 10
  park_at_dawn: true
  dawn_type: astronomical  # astronomical (-18°), nautical (-12°), civil (-6°)
  observer:
    latitude: 0.0
    longitude: 0.0
```

### Control lock

```yaml
control_lock:
  enabled: true
  ttl_s: 600               # lock expires this long after the holder's last request
```

### Image Watcher

```yaml
image_watcher:
  enabled: true
  watch_path: ""   # blank = auto-mount the Seestar's SMB share under the node's data dir
  debounce_delay: 2
```

---
## Troubleshooting

### "No ALPACA servers found"
- Verify the Seestar is in **Station mode** (joined to your home WiFi), not its own AP/hotspot. The native ALPACA server only comes up in Station mode; the Seestar app shows "connected" in either mode, so that alone doesn't tell you which one you're in.
- Verify the Seestar's firmware is up to date — native ALPACA support requires a recent firmware version.
- Verify the Seestar is powered on and on the same subnet as the node machine
- Bump `alpaca.discovery_timeout` in `config.yaml` to 8–10s if discovery is intermittent — the native firmware responder can be slower to answer than third-party ALPACA servers
- On a shared LAN (an observatory with other observers' Seestars), set `alpaca.pin_default_server: true` so a dropped connection only retries the saved server and never rescans the LAN
- Some routers/APs block UDP broadcast between clients (common on apartment or guest Wi-Fi, and across 2.4/5 GHz bands). Discovery falls back to a TCP sweep of the local /24 when the broadcast gets no reply; the node must still be on the same subnet as the telescope. Also turn on the Seestar's ALPACA server in the Seestar app: Me → Device Settings → Assistive Features → Seestar Alpaca
- macOS may require allowing Python in System Preferences → Privacy & Security

### "ErrorNumber 1: Device not connected"
The ALPACA server responded but the device isn't initialised inside the Seestar app yet. Open the Seestar app first.

### Plate solve fails
- ASTAP not in PATH — set `photometry.astap_path` to the full binary path
- Star database not installed — ask Claude to run `install_star_catalog` (it installs into `~/Library/Application Support/TelescopeNet/astap/`, no password)
- Increase `astap_search_radius` if the image is very wide field

### AAVSO submission rejected
Check `aavso_submissions/YYYY-MM-DD/*_response.txt` for the raw WebObs error message. Common causes: invalid observer code, target name not in AAVSO VSX, date out of range. Preview with `node_aavso_submit` (dry run) or `aavso.dry_run: true` to validate format before a live submission.

### Photometry quality always "poor"
- Low SNR: increase exposure time (up to `photometry.max_exposure_s`) or check sky conditions
- Too few comparison stars: APASS/Gaia fallbacks help for targets outside AAVSO VSX coverage
- Large ZP scatter: poor seeing or clouds; scatter contributes directly to uncertainty

### "Host is down" despite Seestar app showing connected
The ALPACA HTTP server has wedged while the core firmware remains operational. The Seestar app talks to the firmware directly; ALPACA is a separate HTTP service that can fail independently. Recovery: **Settings → Restart** in the Seestar app (a full firmware reboot, not just app relaunch).

### SafetyManager unsafe after a disconnect
If the telescope is unreachable for longer than `disconnect_timeout`, the SafetyManager parks and marks itself unsafe. This clears by itself on the first successful heartbeat or reconnect; a restart is no longer needed. A dawn latch also clears itself once the sun is back below the threshold.

Root causes: Seestar WiFi drop, Seestar app crash, host machine sleep.

### MCP tools do not appear in Claude
Run `TelescopeNetNode --doctor`. Claude reads its tool list only at startup, so quit and reopen it after the installer registers the server.

### "ErrorNumber 1024: Method Unpark is not implemented"
The Seestar S50 ALPACA driver does not implement `Unpark`. Unpark from within the Seestar app. The dashboard Unpark button has no effect on this device.

### "CoverCalibrator connect failed: 400 Client Error"
Non-fatal — no cover calibrator device is configured at ALPACA index 0. Suppress with `devices.covercalibrator.enabled: false` in `config.yaml`.

### Dawn parking not triggering
- `observer.latitude` and `observer.longitude` must be non-zero
- At mid-latitudes in summer the sun may not reach −18° — try `dawn_type: nautical`

---

## Technology Stack

| Layer | Technology | Notes |
|-------|-----------|-------|
| Node Agent | Python 3.12 (CI) / Flask | Supported on macOS only for now |
| Chat interface | MCP (`mcp>=2.0`) | `telescope_mcp/`, registered with Claude Desktop by the installer |
| Telescope control | ALPACA REST — Seestar's native server (Station mode) or [seestar_alp](https://github.com/smart-underworld/seestar_alp) | Vendor-neutral; node agent is a pure ALPACA client either way |
| Plate solving | ASTAP or Astrometry.net (`solve-field`) | Bayer frames solved from a luminance copy |
| Image stacking | NumPy + RANSAC | Sub-pixel alignment, no external binaries |
| Photometry | astropy + photutils + custom aperture code | Differential against AAVSO/APASS/Gaia comp stars |
| Cloud server | Python / Flask + gunicorn | Deployed on Railway |
| Database | PostgreSQL | `DATABASE_URL` |
| Member auth | PBKDF2-SHA256 + bearer tokens | 260K rounds, per-user salt, hashed token storage |
| Sleep prevention | OS-native APIs | `caffeinate` (Mac) |
| Packaging | PyInstaller | signed/notarized .pkg (Mac) |
| Marketing site | HTML/CSS/JavaScript (static) | `tour.html` — interactive scrollytelling, Aladin Lite sky vis, live API data |
| AI member support | OpenRouter (Claude Haiku) | Rate-limited help chat; queues safe config patches for node agents |

## License

MIT — see [LICENSE](LICENSE).
