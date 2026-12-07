#!/usr/bin/env python3
"""Fleet load harness: drive N simulated nodes against a running cloud.

Why this exists: the digital twin (``python -m sim``) exercises the solver
only. Nothing else in the repo exercises the HTTP + auth + database path at
fleet size, which is where scaling limits actually bite (thread starvation by
SSE streams, per-request auth cost, heartbeat write amplification).

Two steps. Use a *scratch* database and a *staging* cloud -- never production.

    # 1. insert N synthetic nodes straight into the DB (registration is rate
    #    limited per IP, and would hit external light-pollution APIs)
    DATABASE_URL=postgresql://... python scripts/fleet_load.py seed \\
        --count 100 --out /tmp/fleet.json            # add --legacy-scrypt to
                                                     # reproduce old key hashes
    # 2. run the fleet against the cloud
    python scripts/fleet_load.py run --base http://localhost:8800 \\
        --creds /tmp/fleet.json --duration 60 --fast-frac 0.33 --sse
    # (--sse-base http://localhost:8810 to stream from a separate realtime service)

Each node runs the same loops as ``src/cloud_communicator.py``: heartbeat
(5 s while "observing", 60 s idle), plan/interrupt/tonight polling (300 s),
and one held-open SSE stream. ``--speed K`` divides every interval by K to
compress a night into minutes. A separate probe thread hits ``/health`` once a
second: if that latency or error rate climbs, the API is saturated, whatever
the individual node loops report.

Output: per-endpoint count / errors / p50 / p95 / p99 (ms) and the SSE tally.
Exit status is 1 if the error rate exceeds ``--max-error-rate`` or SSE streams
fail to connect, so it can gate a pipeline.
"""

import argparse
import json
import os
import random
import secrets
import statistics
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

HEARTBEAT_IDLE_S = 60.0
HEARTBEAT_FAST_S = 5.0
PLAN_POLL_S = 300.0


# ── seeding ───────────────────────────────────────────────────────────────────

def cmd_seed(args) -> int:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from cloud import db, registry

    url = args.db or os.environ.get("DATABASE_URL", "")
    if not url:
        print("set DATABASE_URL or pass --db", file=sys.stderr)
        return 2
    db.init(url)
    hasher = registry._hash_api_key_scrypt if args.legacy_scrypt else registry._hash_api_key
    now = datetime.now(timezone.utc).isoformat()
    creds = []
    for i in range(args.count):
        node_id = f"load_{secrets.token_hex(3)}_{i:03d}"
        key = secrets.token_urlsafe(32)
        lon = -180.0 + 360.0 * (i + 0.5) / args.count          # spread in longitude
        lat = random.Random(i).uniform(-50.0, 55.0)
        db.execute(
            "INSERT INTO nodes (node_id, api_key, latitude, longitude, "
            "registered_at, status) VALUES (%s,%s,%s,%s,%s,'active')",
            (node_id, hasher(key), round(lat, 3), round(lon, 3), now))
        creds.append({"node_id": node_id, "api_key": key})
    with open(args.out, "w") as fh:
        json.dump(creds, fh)
    fmt = "scrypt" if args.legacy_scrypt else "sha256"
    print(f"seeded {len(creds)} nodes ({fmt} key hashes) -> {args.out}")
    return 0


# ── load run ──────────────────────────────────────────────────────────────────

class Stats:
    def __init__(self):
        self._lock = threading.Lock()
        self.lat = defaultdict(list)        # label -> [ms]
        self.err = defaultdict(int)
        self.sse_ok = 0
        self.sse_fail = 0
        self._pending = {}                  # token -> (label, start time)
        self._closed = False

    def begin(self, label: str):
        token = object()
        with self._lock:
            self._pending[token] = (label, time.perf_counter())
        return token

    def end(self, token, ok: bool) -> None:
        with self._lock:
            if not self._closed:
                label, t0 = self._pending.pop(token)
                self._add(label, (time.perf_counter() - t0) * 1000.0, ok)

    def _add(self, label: str, ms: float, ok: bool) -> None:
        if label == "sse":                  # connect attempts are only tallied
            self.sse_ok += ok
            self.sse_fail += not ok
            return
        self.lat[label].append(ms)
        if not ok:
            self.err[label] += 1

    def close(self, grace_s: float) -> None:
        """Wait up to grace_s for attempts in flight; the rest count as failed."""
        deadline = time.perf_counter() + grace_s
        while self._pending and time.perf_counter() < deadline:
            time.sleep(0.05)
        with self._lock:
            self._closed = True             # results are frozen from here on
            for label, t0 in self._pending.values():
                self._add(label, (time.perf_counter() - t0) * 1000.0, False)
            self._pending.clear()


def _pct(vals, q):
    if not vals:
        return float("nan")
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(round(q * (len(vals) - 1))))]


def run_node(cred, base, stats, stop, fast, speed, use_sse, timeout, sse_base=""):
    import requests
    sess = requests.Session()
    hdr = {"X-Node-Id": cred["node_id"], "X-Api-Key": cred["api_key"]}

    def call(label, method, path, **kw):
        token = stats.begin(label)
        ok = False
        try:
            r = sess.request(method, base + path, headers=hdr, timeout=timeout, **kw)
            ok = r.status_code < 400
        except Exception:
            pass
        stats.end(token, ok)

    def heartbeat_loop():
        # Desynchronise starts across one of this node's own intervals, so
        # fast-heartbeat nodes reach steady state immediately.
        stop.wait(random.uniform(
            0, (HEARTBEAT_FAST_S if fast else HEARTBEAT_IDLE_S) / speed))
        while not stop.is_set():
            interval = (HEARTBEAT_FAST_S if fast else HEARTBEAT_IDLE_S) / speed
            body = {"conditions": {"utc_offset_hours": 0.0, "sky_temp_c": -20.0},
                    "heartbeat_s": interval,
                    "state": {"phase": "exposing" if fast else "idle",
                              "is_dark": bool(fast), "sky_clear": 0.9,
                              "target_name": "T CrB" if fast else ""}}
            call("heartbeat", "POST", "/api/v1/nodes/heartbeat", json=body)
            stop.wait(interval)

    def poll_loop():
        stop.wait(random.uniform(0, PLAN_POLL_S / speed))
        while not stop.is_set():
            for label, path in (("plan", "/api/v1/plan"),
                                ("interrupts", "/api/v1/interrupts"),
                                ("tonight", "/api/v1/nodes/tonight")):
                if stop.is_set():
                    return
                call(label, "GET", path)
            stop.wait(PLAN_POLL_S / speed)

    def sse_loop():
        import requests as rq
        token = stats.begin("sse")
        connected = False
        try:
            with rq.get((sse_base or base) + "/api/v1/stream",
                        params={"node_id": cred["node_id"], "api_key": cred["api_key"]},
                        stream=True, timeout=(10, 65)) as r:
                if r.status_code != 200:
                    stats.end(token, False)
                    return
                connected = True
                stats.end(token, True)
                for _ in r.iter_lines():          # hold the stream open
                    if stop.is_set():
                        return
        except Exception:
            if connected:
                stats.sse_fail += 1         # dropped after connecting
            else:
                stats.end(token, False)

    loops = [heartbeat_loop, poll_loop] + ([sse_loop] if use_sse else [])
    return [threading.Thread(target=fn, daemon=True) for fn in loops]


def probe_loop(base, stats, stop, timeout):
    import requests
    while not stop.is_set():
        token = stats.begin("PROBE /health")
        ok = False
        try:
            ok = requests.get(base + "/api/v1/health", timeout=timeout).status_code < 400
        except Exception:
            pass
        stats.end(token, ok)
        stop.wait(1.0)


def cmd_run(args) -> int:
    with open(args.creds) as fh:
        creds = json.load(fh)[: args.nodes or None]
    n_fast = int(round(len(creds) * args.fast_frac))
    stats, stop = Stats(), threading.Event()
    threads = []
    for i, c in enumerate(creds):
        threads += run_node(c, args.base.rstrip("/"), stats, stop, i < n_fast,
                            args.speed, args.sse, args.timeout,
                            args.sse_base.rstrip("/"))
    probe = threading.Thread(target=probe_loop, daemon=True,
                             args=(args.base.rstrip("/"), stats, stop, args.timeout))
    print(f"{len(creds)} nodes ({n_fast} fast-heartbeat), sse={args.sse}, "
          f"speed x{args.speed}, {args.duration:.0f}s against {args.base}")
    for t in threads:
        t.start()
        time.sleep(0.005)      # don't open 300 sockets in one instant
    probe.start()
    time.sleep(args.duration)
    stop.set()
    stats.close(args.timeout + 1.0)

    print(f"\n{'endpoint':<16}{'n':>7}{'err':>6}{'p50':>9}{'p95':>9}{'p99':>9}   (ms)")
    total = bad = 0
    for label in sorted(stats.lat):
        v = stats.lat[label]
        print(f"{label:<16}{len(v):>7}{stats.err[label]:>6}"
              f"{_pct(v, .5):>9.1f}{_pct(v, .95):>9.1f}{_pct(v, .99):>9.1f}")
        if not label.startswith("PROBE"):
            total += len(v)
            bad += stats.err[label]
    if args.sse:
        print(f"\nSSE streams: {stats.sse_ok} connected, {stats.sse_fail} failed "
              f"of {len(creds)}")
    rate = bad / total if total else 1.0
    print(f"node request error rate: {rate:.2%} ({bad}/{total})")
    sse_bad = args.sse and stats.sse_fail > 0
    return 1 if (rate > args.max_error_rate or sse_bad) else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("seed", help="insert synthetic nodes into a scratch DB")
    sp.add_argument("--count", type=int, default=100)
    sp.add_argument("--out", default="fleet_creds.json")
    sp.add_argument("--db", default="")
    sp.add_argument("--legacy-scrypt", action="store_true",
                    help="store old slow scrypt key hashes (before/after comparison)")
    rp = sub.add_parser("run", help="drive the fleet against a cloud")
    rp.add_argument("--base", required=True)
    rp.add_argument("--creds", required=True)
    rp.add_argument("--nodes", type=int, default=0, help="use only the first N creds")
    rp.add_argument("--duration", type=float, default=60.0)
    rp.add_argument("--fast-frac", type=float, default=0.33,
                    help="fraction of nodes observing (5 s heartbeat)")
    rp.add_argument("--speed", type=float, default=1.0)
    rp.add_argument("--sse", action="store_true", help="hold one SSE stream per node")
    rp.add_argument("--sse-base", default="",
                    help="separate realtime service URL (default: same as --base)")
    rp.add_argument("--timeout", type=float, default=15.0)
    rp.add_argument("--max-error-rate", type=float, default=0.01)
    args = ap.parse_args(argv)
    return {"seed": cmd_seed, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
