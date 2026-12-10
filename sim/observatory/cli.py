"""
``python -m sim observatory``: run one or more simulated Seestars.

    python -m sim observatory
        One fake Seestar on 127.0.0.1:32323 at a site where it is midnight
        now, so it can be tested in the daytime.

    python -m sim observatory --instances 3 --scenario starfront_2026_10_05
        Three on ports 32323-32325, each with its own serial, all reproducing
        the 2026-10-05 Starfront night.

    python -m sim observatory --list-faults
        The fault catalogue and the named scenarios.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from datetime import datetime, timezone
from typing import Optional

from .. import skymath
from .devices import ObservatoryConfig
from .faults import CATALOG, SCENARIOS, parse_fault_arg
from .render import PROFILES
from .server import ObservatoryServer


def midnight_longitude(when: Optional[datetime] = None) -> float:
    """East longitude where it is local solar midnight at ``when``.

    The NodeAgent's dawn watchdog and the AAVSO airmass checks use the real
    sun, so a daytime test needs a site where it is night now.
    """
    when = when or datetime.now(timezone.utc)
    sun_ra, _ = skymath.sun_radec(when)
    lon = (sun_ra + 180.0 - skymath.gmst_deg(when)) % 360.0
    lon = (lon + 180.0) % 360.0 - 180.0
    return round(lon, 2)


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--instances", type=int, default=1,
                    help="how many observatories, on consecutive ports")
    ap.add_argument("--port", type=int, default=32323,
                    help="Alpaca port of the first instance (the Seestar's own is 32323)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on; keep 127.0.0.1 unless you mean "
                         "other machines to find it")
    ap.add_argument("--discovery", action="store_true",
                    help="answer Alpaca UDP discovery on 32227 (first instance only)")
    ap.add_argument("--profile", default="seestar_s50", choices=sorted(PROFILES))
    ap.add_argument("--lat", type=float, default=31.5)
    ap.add_argument("--lon", default="midnight",
                    help="east longitude in degrees, or 'midnight' for a site "
                         "where it is the middle of the night now (default)")
    ap.add_argument("--elevation", type=float, default=500.0)
    ap.add_argument("--seed", type=int, default=1,
                    help="picks the sky; every instance shares it")
    ap.add_argument("--slew-rate", type=float, default=8.0, help="degrees per second")
    ap.add_argument("--fault", action="append", default=[],
                    metavar="NAME[:k=v,...]", help="turn a fault on (repeatable)")
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), default=None)
    ap.add_argument("--comparison-file", default=None,
                    help="keep a photometry comparison-star file for the planted "
                         "variables here (first instance; others get -2, -3...)")
    ap.add_argument("--no-plant", action="store_true",
                    help="don't plant a variable star at each new goto target")
    ap.add_argument("--list-faults", action="store_true")
    ap.add_argument("--json", action="store_true",
                    help="print the instances as one JSON line once they are up")
    ap.add_argument("--duration", type=float, default=0.0,
                    help="stop after this many seconds (0: run until Ctrl-C)")


def resolve_longitude(value) -> float:
    return midnight_longitude() if str(value) == "midnight" else float(value)


def build_servers(args, comparison_files: Optional[list] = None) -> list:
    """One ObservatoryServer per instance, faults applied, not yet started.

    ``comparison_files`` (one path per instance) overrides the numbered
    names derived from ``--comparison-file``.
    """
    lon = resolve_longitude(args.lon)
    servers = []
    for i in range(args.instances):
        n = i + 1
        cfile = args.comparison_file
        if cfile and i:
            stem, dot, ext = cfile.rpartition(".")
            cfile = f"{stem}-{n}.{ext}" if dot else f"{cfile}-{n}"
        if comparison_files is not None:
            cfile = comparison_files[i]
        model = PROFILES[args.profile].model.replace("ZWO ", "")
        cfg = ObservatoryConfig(
            name=f"{model} (TTN sim {n})" if args.instances > 1 else f"{model} (TTN sim)",
            serial=f"SIM-{args.profile.upper().replace('_', '-')}-{n:04d}",
            profile=args.profile, lat=args.lat, lon=lon,
            elevation=args.elevation, seed=args.seed,
            slew_rate_deg_s=args.slew_rate, plant_variables=not args.no_plant,
            comparison_file=cfile)
        # --port 0 means "any free port" for every instance, not 0, 1, 2...
        port = args.port + i if args.port else 0
        srv = ObservatoryServer(cfg, host=args.host, port=port,
                                discovery=args.discovery and i == 0)
        if args.scenario:
            srv.obs.faults.apply_scenario(args.scenario)
        for spec in args.fault:
            name, params = parse_fault_arg(spec)
            srv.obs.faults.enable(name, **params)
        srv.obs.sync_faults()
        servers.append(srv)
    return servers


def describe(servers: list) -> list:
    return [{"name": s.cfg.name, "serial": s.cfg.serial, "alpaca": s.base_url,
             "host": s.host, "port": s.port,
             "control": s.base_url + "/sim/v1/state",
             "site": {"lat": s.cfg.lat, "lon": s.cfg.lon},
             "faults": sorted(s.obs.faults.active())} for s in servers]


def print_catalog() -> None:
    print("Faults (turn on with --fault NAME[:k=v,...] or POST /sim/v1/faults):\n")
    for spec in CATALOG.values():
        extra = f" [{spec.issue}]" if spec.issue else ""
        defaults = (" defaults: " + ", ".join(f"{k}={v}" for k, v in spec.defaults.items())
                    if spec.defaults else "")
        print(f"  {spec.name}{extra}\n      {spec.summary}{defaults}")
    print("\nScenarios (--scenario NAME):\n")
    for name, sc in SCENARIOS.items():
        print(f"  {name}\n      {sc['summary']}")


def run(args) -> int:
    if args.list_faults:
        print_catalog()
        return 0
    servers = build_servers(args)
    for s in servers:
        s.start()
    info = describe(servers)
    if args.json:
        print(json.dumps(info), flush=True)
    else:
        sun = skymath.sun_alt(servers[0].cfg.lat, servers[0].cfg.lon,
                              datetime.now(timezone.utc))
        print(f"[sim observatory] {len(servers)} simulated "
              f"{servers[0].obs.profile.model} at lat {servers[0].cfg.lat}, "
              f"lon {servers[0].cfg.lon} (sun {sun:+.1f}°)")
        for row in info:
            faults = ", ".join(row["faults"]) or "no faults"
            print(f"  {row['name']:<28} {row['alpaca']}  serial {row['serial']}  ({faults})")
        print("  ground truth: <alpaca>/sim/v1/state    faults: <alpaca>/sim/v1/faults")
        print("Ctrl-C to stop.", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ValueError, AttributeError):
        pass
    stop.wait(args.duration if args.duration > 0 else None)
    for s in servers:
        s.stop()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sim observatory",
                                 description="Simulated Seestar(s) behind ASCOM Alpaca")
    add_arguments(ap)
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
