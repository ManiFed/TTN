# Simulated Seestar (`sim/observatory`)

A fake ZWO Seestar behind ASCOM Alpaca, with a simulated sky behind the
camera. It lets the NodeAgent, the Telescope Net MCP and the AI agents that
drive them run the whole nightly flow (connect, slew, expose, plate-solve,
center, photometry, AAVSO dry run) in the daytime, on a laptop or in CI,
with as many telescopes as you like, and with the faults real nights have
shown us switched on at will.

The fleet digital twin next to it (`sim/*.py`, `SIMULATION.md`) answers a
different question: how CHORUS shares the fleet's nights. This package does
not touch it.

## Quick start

```bash
python -m sim observatory                        # one Seestar on 127.0.0.1:32323
python -m sim observatory --instances 3          # ports 32323, 32324, 32325
python -m sim observatory --scenario starfront_2026_10_05
python -m sim observatory --fault tracking_ignored --fault capture_active:window_s=10
python -m sim observatory --list-faults          # catalogue + scenarios
```

Point a NodeAgent at it like a real Seestar (`node_connect_alpaca` with host
`127.0.0.1` and the port), or set `alpaca.default_server.address`/`port` in
its `config.yaml`. Only numpy is needed to run the simulator itself. To get
the NodeAgent set up too, use a rig (next section).

By default the site is wherever it is **midnight right now** (`--lon
midnight`), at latitude 31.5° N. The NodeAgent's dawn watchdog and the
photometry airmass checks use the real sun, so a daytime test needs a site
where it is night. Pass `--lon -99.2` for a fixed site.

## Rigs: a NodeAgent on every simulated Seestar

```bash
python -m sim rig                                    # 1 Seestar + 1 NodeAgent
python -m sim rig --instances 3 --scenario starfront_2026_11_12
python -m sim rig --no-connect                       # the agent has to connect it
python -m sim rig --mcp-config rigs.json             # mcpServers file for the agents
python -m sim rig --json --duration 3600             # machine-readable, stops after an hour
```

A rig is a simulated Seestar plus the real NodeAgent from `src/`
(`python -m src.main_service --data-dir <rig folder> --port <port>`),
connected to it. Each rig has its own folder (`config.yaml`, `node.out`,
`logs/`, FITS, `aavso_submissions/`) and its own ports, so several AI agents
can each run the whole nightly flow at once without touching each other.
NodeAgent ports start at **5180**, so a NodeAgent already running on 5173 is
never touched; `--node-port` moves them.

The launcher prints, for each rig, the MCP command an agent runs:

```bash
cd <repo> && TELESCOPE_MCP_AGENT_BASE=http://127.0.0.1:5180 TELESCOPE_MCP_ENV=sim \
    python -m telescope_mcp.local_server --local
```

`--local` serves the telescope tools only, with no Telescope Net account, so a
test agent can't attach a simulated node to your real account. Each rig's
NodeAgent also has its LAN discovery pointed at a port no Seestar answers on,
so a simulated outage can't make it reconnect to a real telescope on your
network.

`--mcp-config FILE` writes the same as an `mcpServers` JSON file
(`ttn-sim-1`, `ttn-sim-2`, ...) for Claude Desktop, Claude Code or any other
MCP client.

What the rig's NodeAgent config changes from the repository's `config.yaml`:

| Setting | Rig value | Why |
|---|---|---|
| `cloud.enabled` | `false`, no key | nothing reaches the Telescope Net cloud |
| `aavso.dry_run`, `submit_from_node` | `true`, `false`; no credentials; observer code `XSIMU` | the AAVSO step runs and saves its file in the rig folder, and never posts |
| `photometry.astap_path` | the rig's `astap-sim` script | plate solving against the simulated sky (below) |
| `photometry.comparison_catalogs` | `["file"]`, the simulator's comparison file | comparison stars for the planted variables, no catalog service |
| `photometry.survey_enabled` | `false` | no Gaia queries |
| `observatory`, `safety.observer` | the simulator's site | the dawn watchdog sees the same night as the sky |
| `commissioning`, `image_watcher`, `pier_cam` | off | no hardware to watch |

`--no-node` writes the configs and starts only the simulators, for running
the NodeAgent yourself (for example the packaged app with `--data-dir`).

The NodeAgent needs its own packages (`pip install -r requirements.txt`); the
simulators still need only numpy.

## What is simulated

| Part | Model |
|---|---|
| Sky | A deterministic all-sky star field per `--seed` (star counts follow a simple V-magnitude law down to V 16.5), plus variable stars. Every new goto target gets a **planted variable** at exactly the commanded position, with a known sine light curve, so photometry can be checked against ground truth. |
| Camera | Seestar S50 by default: 1080 × 1920 portrait frames, 2.9 µm pixels, 250 mm focal length (2.39″/px), RGGB mosaic (`SensorType` 2), 16-bit. Stars are pixel-integrated Gaussians; sky background follows the real sun altitude; Poisson and read noise; fixed hot pixels. A pointing that moves during the exposure draws trails. Also `seestar_s30` and `refractor_80` (mono, equatorial) profiles. |
| Mount | Alt-az, with field rotation. It separates what the mount **believes** (its own site and clock, sync corrections) from what is **true**, which is where the real Seestar faults live. Slews take time; tracking follows the mount's own idea of the target. |
| Filter wheel | `Dark`, `IR Cut`, `LP` (the dark filter gives a blank frame). |
| Focuser | 0–2600 steps, best focus at 1580; defocus widens the stars. |
| Weather | Transparency, seeing and passing clouds, set through the control API. |

The Alpaca image array comes back row-major, `[row][column]`, which is what
the Seestar's driver does and what the NodeAgent expects. Start with
`ObservatoryConfig(array_order="spec")` for the Alpaca-spec `[x][y]` order.

## Faults

Each fault reproduces something a real Seestar did on a real night. Turn
them on with `--fault`, a `--scenario`, or at runtime through the control
API.

| Fault | What happens | Issue |
|---|---|---|
| `pointing_offset` | Gotos report the target but land `alt_deg`/`az_deg` away; a plate solve and sync fixes it nearby | #148 |
| `clock_offset` | The mount's clock is off by `seconds`; 2 h puts gotos 30° away | #148 |
| `tracking_ignored` | `tracking: true` but the axes stand still; stars trail | #149 |
| `jump_after_readout` | After readout the mount jumps to a stale position | #120, #131 |
| `capture_active` | The next StartExposure fails with 1279 "capture is active" until AbortExposure | #133 |
| `imageready_race` | ImageReady turns true while the camera still says exposing; imagearray says "no image available" | #128 |
| `truncated_image` | imagearray returns only the first `rows` rows | #120 |
| `no_light` | Bias, noise and hot pixels, no stars | #202 |
| `park_not_implemented` | Park answers 1024 "Method Park not implemented in this driver" | #203 |
| `park_reports_fixed_coords` | A parked mount reports a fixed RA/Dec | |
| `camera_disconnected` | The camera's first `failures` connects fail with 1031 | #210 |
| `sync_invalid_operation` | SyncToCoordinates fails with 1035 | #148 |
| `slew_never_finishes` | `slewing` stays true until AbortSlew | |
| `uncommanded_slew` | After `after_s` the mount slews on its own and keeps tracking | #135 |
| `network_drop` | For `seconds`, Alpaca requests hang and are dropped | #131 |
| `http_errors` | A share `rate` of requests get HTTP 500 | |
| `solver_no_solution`, `solver_timeout` | The fake ASTAP fails or hangs | #148, #202 |

Scenarios bundle them: `starfront_2026_09_16`, `starfront_2026_10_05`,
`starfront_2026_11_12`, `starfront_2026_12_06` and `seestar_stock` (a
healthy Seestar with its known quirks).

## Control API

Not part of Alpaca, and the NodeAgent never calls it. Tests and agents use
it to set up a night and to check results against the truth.

```bash
curl localhost:32323/sim/v1/state            # mount truth, camera, variables, events
curl localhost:32323/sim/v1/frame            # last frame: true centre, trail, WCS
curl localhost:32323/sim/v1/errors           # the last 50 Alpaca errors it returned, and why
curl localhost:32323/sim/v1/faults           # catalogue + active faults
curl -X POST localhost:32323/sim/v1/faults -H 'Content-Type: application/json' \
     -d '{"enable": {"pointing_offset": {"az_deg": 30}}}'
curl -X POST localhost:32323/sim/v1/faults -d '{"scenario": "starfront_2026_11_12"}' \
     -H 'Content-Type: application/json'
curl -X POST localhost:32323/sim/v1/faults -d '{"enable": ["tracking_ignored", "solver_no_solution"]}' \
     -H 'Content-Type: application/json'                # names alone take the defaults
curl -X POST localhost:32323/sim/v1/faults -d '{"clear": true}' -H 'Content-Type: application/json'
curl -X POST localhost:32323/sim/v1/weather -d '{"transparency": 0.4}' -H 'Content-Type: application/json'
curl localhost:32323/sim/v1/variables        # planted variables and their light curves
curl -X POST localhost:32323/sim/v1/reset    # fresh, parked, no faults
```

`state` reports `true_error_deg`: how far the real optical axis is from the
target, whatever the mount says. That is the number to check after a
center.

## Plate solving without ASTAP

`python -m sim.observatory.solver` takes ASTAP's command line (`-f FILE -ra
H -spd D -r R -update [-fov F]`) and writes the WCS into the FITS header the
way ASTAP does, solving against the same simulated sky. It detects stars in
the pixels and matches them, so it fails where ASTAP fails: a hint farther
off than the search radius gives `No solution found!`, a blank frame gives
`Only N stars`. It searches at most 10° from the hint. Use it as
`photometry.astap_path` through a small wrapper:

```bash
#!/bin/sh
exec python -m sim.observatory.solver --seed 1 --control http://127.0.0.1:32323 "$@"
```

`--seed` must match the observatory's. `--control` lets the solver faults
apply. A rig writes this script for you (`<rig folder>/astap-sim`, or
`astap-sim.cmd` on Windows).

## Comparison stars

Photometry needs comparison stars with known magnitudes. Start the
observatory with `--comparison-file comps.json` and set the NodeAgent's
`photometry.comparison_star_file` to the same path with
`comparison_catalogs: ["file"]`. Each new goto target adds its field's stars
to the file (V 9 to 14.5, none within 30″ of a variable). A rig sets this
up on its own.

## Test campaign

`python -m sim campaign` (`make campaign`) drives a real NodeAgent through the
nightly flow and checks each step against what the telescope really did:
connect, re-arm, unpark, tracking, a few short gotos, plate-solve
centering, a 20 s tracking check, an exposure, a frame check (trailing),
focuser and filter wheel, the NodeAgent's own refusals (below-horizon
gotos, a one-hour exposure, NaN coordinates), and park.

```bash
python -m sim campaign                    # healthy simulated Seestar
python -m sim campaign --matrix           # + every Starfront scenario
python -m sim campaign --fault tracking_ignored
python -m sim campaign --omnisim 127.0.0.1:11111   # ASCOM Alpaca Simulators
```

A step is `fail` when TTN misbehaved or missed a fault (a bug to fix) and
`fault` when the telescope misbehaved: under `starfront_2026_10_05` the
gotos land 30° off, which is a fault, and centering must then put the mount
on target or the `center` step fails. The report goes to
`sim_results/campaign/<time>/` as `REPORT.md` and `campaign.json`, with the
NodeAgent's log tail and the simulator's last Alpaca errors for each
failure. The exit code is non-zero when any step failed.

`--omnisim` runs the same flow (without centering and the frame check) on
the [ASCOM Alpaca Simulators](https://github.com/ASCOMInitiative/ASCOM.Alpaca.Simulators),
a second Alpaca implementation that checks the protocol strictly. Start it
on loopback first: `./ascom.alpaca.simulators --urls=http://127.0.0.1:11111`.

### Safety envelope and real telescopes

Every goto is checked by the campaign before it is sent, not left to the
NodeAgent: altitude floor and ceiling (`--min-alt 30 --max-alt 80`), an
azimuth window (`--az-min/--az-max`, may wrap through north), a cap per
goto (`--max-slew 90`; the first goto out of park is bounded by altitude
only), a cap on exposure (`--max-exposure 10`) and, on a real telescope, a
sun limit (`--max-sun-alt -12`). A watchdog checks the mount's reported
position against the same envelope every 2 s. A failed step, an envelope
breach, a NodeAgent that stops answering, SIGTERM or Ctrl-C parks the
telescope, falling back to Alpaca `park` (and tracking off) when the
NodeAgent cannot, and the run stops there.

```bash
python -m sim campaign --real http://127.0.0.1:5173 --confirm-real \
    --allow-host 172.22.6.32
```

`--real` drives a NodeAgent that is already connected to the telescope.
The campaign never connects, discovers or reconnects. Before every command
it checks that the NodeAgent is connected to a host in `--allow-host` and
sends nothing otherwise: on a shared site such as Starfront, the LAN has
other observers' telescopes on it. The below-horizon refusal probes run on
simulators only, and a device fault parks a real telescope like a failure.
It needs only `requests` and this repository, so it runs from a checkout on
the Mac next to the telescope.

For a Seestar, add `--seestar-native`. A stock Seestar has no Alpaca
Park, and a NodeAgent without the #203 fix can leave its arm open. With
this flag, every park (the final one, emergency parks and the end-of-run
check) folds the arm with the Seestar's native `scope_park` (TCP 4700)
unless `get_device_state` already reports `mount.close: true`, and opens
a natively folded arm with `scope_move_to_horizon` before tracking. It only
connects to the NodeAgent's allowed host. The run counts as parked only
once the arm reports closed. If the NodeAgent's own park fails, the park
step still fails, even when the native fold closes the arm.

## Safety

The simulator names itself like a Seestar (`Seestar S50 (TTN sim)`, serial
`SIM-...`) so the NodeAgent's identity check accepts it. To keep a real
NodeAgent on a real observing network from picking it up, it listens on
`127.0.0.1` and does not answer UDP discovery unless you pass `--host` and
`--discovery`. A loopback server answers discovery only on loopback; with
`--host` set to a LAN address or `0.0.0.0`, discovery listens on every
interface, because NodeAgent finds telescopes by broadcasting to
`255.255.255.255`.
Use AAVSO `dry_run: true` with it: its variables are made up.

## Tests

```bash
python -m pytest tests/test_sim_observatory.py tests/test_sim_rig.py -q
```

`test_sim_rig.py` ends with the whole nightly flow through a real NodeAgent
(connect, slew, expose, plate solve, photometry against the planted
variable's true magnitude, AAVSO dry-run file). It is skipped where the
NodeAgent's packages are not installed.

They include the NodeAgent's own Alpaca client running a frame and the
Seestar park fallback against the simulator.
