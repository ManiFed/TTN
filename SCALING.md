# Scaling to ~100 nodes

Where the limits are, what has been fixed, and what remains. The scheduling
algorithm is not the constraint; the serving path and failure handling are.

## What the solver costs (`python -m sim sweep-nodes`, solver only, seed 42)

| Fleet | CHORUS (2 nights) | Legacy `network_planner` (1 night) |
|---|---|---|
| 10 | 1.9 s | 1.4 s |
| 25 | n/a | 9.2 s |
| 50 | 10.6 s | 39.9 s |
| 100 | 19.8 s | n/a |
| 200 | 35.4 s | n/a |

CHORUS is ~linear (~10 s per night's plan at 100 nodes); legacy is ~quadratic.
Keep `scheduler.chorus` on. Excludes DB, astropy and weather I/O.

## Measuring the serving path: `scripts/fleet_load.py`

Drives N synthetic nodes (heartbeat 5 s observing / 60 s idle, plan polling, one
SSE stream each) against a cloud and reports per-endpoint p50/p95/p99, errors,
and a `/health` probe. Use a scratch database and a staging cloud, never
production. See the script docstring for the two-step `seed` / `run` usage.

Results, 100 nodes, 33% observing, production gunicorn (`-w 1 --threads 8`),
local Postgres (`fsync=off`, no network hop: absolute numbers are optimistic,
the before/after ratios are what matter):

| Scenario | heartbeat p50 / p99 | node req. errors | SSE streams |
|---|---|---|---|
| Before: scrypt keys, no SSE | 38.9 / 64 ms | 0% | n/a |
| Before: SSE embedded in API (the default) | all time out | 100% (API wedged) | 8 of 100 |
| After: fast key hash, no SSE | 5.5 / 20 ms | 0% | n/a |
| After: embedded SSE, capped (default 4) | 5.4 / 42 ms | 0% | 4 (96 poll) |
| After: separate gevent realtime service | 5.0 / 14 ms | 0% | 100 of 100 |

## Fixed

1. **Per-request auth cost.** Node keys are server-generated 256-bit tokens, so
   a slow KDF added ~30 ms CPU to every request for no security. New keys are
   stored as `sha256$...`; legacy `scrypt$` rows verify once and upgrade
   themselves on first successful auth (`cloud/registry.py`).
2. **SSE starving the API.** With `EMBED_REALTIME=1` (default) each connected node
   pinned one of 8 gunicorn threads; 8 nodes took the API (incl. `/health`)
   down. Embedded streams are now capped (`EMBED_REALTIME_MAX_STREAMS`, default
   4); extra nodes get a 503 and poll (`realtime/app.py`).
3. **Synchronised herds.** Heartbeat, plan-poll and SSE-reconnect waits on the
   node now carry +/-10% jitter (`src/cloud_communicator.py`).
4. **Heartbeat write amplification.** A beat used to make up to 5 separately
   committed statements, rewriting the wide `nodes` row (with the
   `last_conditions` JSON) every 5 s per observing node. Now it is one
   transaction (`db.transaction()`): `node_live_state` is upserted on every beat,
   the `nodes` row at most every `HEARTBEAT_DB_WRITE_MIN_S` (default 30 s) and
   immediately on first contact, after a gap, or when the clock state changes.
   The clock-skew write is folded into that same UPDATE. The previous live-state
   row is locked (`FOR UPDATE`) so overlapping beats can't double-accrue dark
   time, and live-state/accounting failures are isolated by savepoints so they
   can never undo the beat. Cost of the throttle: `last_heartbeat` and
   `last_conditions` can lag by up to 30 s; every consumer works in minutes.

   Measured, 100 nodes all observing (20 beats/s, 60 s, Postgres counters):

   | | before | after |
   |---|---|---|
   | commits/s | 64.2 | 21.9 (-66%) |
   | `nodes` row updates/s | 20.1 | 3.1 (-85%) |
   | `node_live_state` writes/s | 20.1 | 19.9 (unchanged by design) |
   | heartbeat p95 / p99 | 19.3 / 40.6 ms | 11.2 / 19.9 ms |

   Local Postgres, so the latency gain understates what a networked DB shows
   (each saved commit is a saved round trip).

5. **DB pool exhaustion.** `psycopg2`'s pool raises `PoolError` the instant it is
   empty, so any burst above the pool size became 500s, and via `/health`
   (Railway restarts on failure) could restart a healthy process. Now
   (`cloud/db.py`): the size is configurable (`DB_POOL_MAX`, default 20;
   `DB_POOL_MIN`), a checkout waits up to `DB_POOL_WAIT_S` (default 10 s) and
   then raises `PoolTimeout` naming the occupancy, a connection the server has
   closed is replaced instead of handed out, and `release()` is idempotent so a
   double release can't over-credit the pool. `/api/v1/health` reports
   `db_pool` (`in_use`, `peak`, `waited`, `wait_s`, `timeouts`, `replaced`).

   Measured with a deliberately undersized pool (3 connections, 8 request
   threads, 100 nodes at 5x speed, 45 s):

   | | before | after |
   |---|---|---|
   | node request errors | 21.4% (997/4651) | 0% |
   | `/health` probe failures | 8 of 44 | 0 |
   | `PoolError` log lines | 3015 | 0 |

   After: 921 checkouts waited, 4.9 s in total (about 5 ms each).

   **Sizing.** Postgres `max_connections` (Railway default about 100) is shared by
   every process. Budget `DB_POOL_MAX` per service so the sum stays under it:
   API (`DB_POOL_MAX`, at least gunicorn threads plus background loops, so 20
   today) + realtime service (its own pool, plus one LISTEN connection) + the
   API's LISTEN connection + operator sessions. If you add API workers or
   replicas, multiply. Watch `db_pool.waited` / `wait_s` / `timeouts` on
   `/health`: steady `waited` growth means raise the pool; any `timeouts` means
   raise it or look for a connection that is never released.

## Do before going past ~10 nodes (config, no code)

- Run the gevent realtime service (`railway.realtime.toml`), set
  `EMBED_REALTIME=0` on the API, and set `cloud.realtime_url` in node configs.
  Without it only `EMBED_REALTIME_MAX_STREAMS` nodes get live push.
- Move background loops off the API process: `RUN_BACKGROUND_LOOPS=0` on the
  API, a second service with it on. A 10-20 s CPU-bound replan currently holds
  the API worker's GIL.
- Confirm a persistent volume (or object storage) backs `cloud_data/`.

## Remaining (not done)

- **Weather prefetch** is serial per site with 15-20 s timeouts and no negative
  caching (`network_planner.py`); prefetch concurrently, cache failures.
- **On-demand plan generation.** `GET /plan` for a node with no current plan
  runs CHORUS in the request; the harness saw 0.3-0.6 s per call (inflated by
  the sandbox having no internet for weather). A cold start could stampede it.
- **Staged node rollout.** No canary/percentage rollout for self-update.
- **Fleet-level alert rollup** (`nights.watch_live` alerts per node).
- **Ingest / plate-solve worker** still runs in the API process
  (`Dockerfile.solver` was never written).
- **Science saturation.** In the sim, accepted measurements did not grow past
  ~50 nodes on the fixed `launch_50_nodes` catalog (328/308/301 at 50/100/200,
  one seed). Run a multi-seed sweep with a scaled catalog to see what 100 nodes
  is actually buying.
