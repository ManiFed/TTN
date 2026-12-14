"""
``python -m sim rig``: simulated Seestars with a real NodeAgent on each.

    python -m sim rig
        One fake Seestar, one NodeAgent connected to it, and the command an
        AI agent (Claude, Grok...) runs to drive that NodeAgent over MCP.

    python -m sim rig --instances 3 --scenario starfront_2026_10_05
        Three independent rigs, so three agents can run the whole nightly
        flow side by side, each against a Seestar that misbehaves the way the
        real one did that night.

Each rig gets its own folder (config.yaml, logs, FITS, AAVSO files) and its
own ports, so nothing is shared between agents. The NodeAgent is the real
one from ``src/``, run as ``python -m src.main_service``; only the telescope
and the plate solver are simulated:

* photometry and centering call a stand-in for ASTAP that solves against
  the simulated sky (``sim.observatory.solver``);
* comparison stars come from a ``file`` catalog the simulator writes for
  every field it is pointed at, so no catalog service is needed;
* AAVSO submission is always a dry run, with no credentials in the config;
* the cloud connection is off.

Nothing here touches the member's own NodeAgent: ports start at 5180, not
5173, and every rig runs from its own folder.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from . import cli as obs_cli
from .render import PROFILES

REPO = Path(__file__).resolve().parents[2]
NODE_PORT = 5180


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def free_udp_port() -> int:
    """A UDP port nothing listens on, for the rig's discovery broadcasts."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _base_config() -> dict:
    """The repository's config.yaml, so a rig runs the NodeAgent's defaults."""
    import yaml
    try:
        with open(REPO / "config.yaml", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
    except (OSError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def node_config(*, sim_host: str, sim_port: int, lat: float, lon: float,
                elevation: float, profile: str, solver_path: str,
                comparison_file: str, n: int, connect: bool = True,
                log_level: str = "INFO", base: Optional[dict] = None,
                telescope_serial: str = "",
                discovery_port: Optional[int] = None,
                clear_filter: str = "") -> dict:
    """The NodeAgent config.yaml for one rig."""
    prof = PROFILES[profile]
    cfg = copy.deepcopy(base if base is not None else _base_config())

    cfg["alpaca"] = {
        **(cfg.get("alpaca") or {}),
        "api_version": 1,
        # The supervisor connects to the default server on its own. Left
        # blank, the agent has to connect (or discover) itself.
        "default_server": {"address": sim_host if connect else "",
                           "port": sim_port},
        # When the sim connection fails (a fault, a restart), the supervisor
        # falls back to LAN discovery and may take a lone Seestar that
        # answers. Real ones answer on 32227, so the rig broadcasts on a port
        # nothing listens on: a simulated outage never reaches real hardware.
        "discovery_port": int(discovery_port) if discovery_port else free_udp_port(),
        "discovery_timeout": 1,
    }
    cfg["devices"] = {
        "telescope": {"enabled": True, "device_number": 0},
        "camera": {"enabled": True, "device_number": 0},
        "focuser": {"enabled": True, "device_number": 0},
        "filterwheel": {"enabled": True, "device_number": 0},
        "covercalibrator": {"enabled": False, "device_number": 0},
    }
    site = {"latitude": lat, "longitude": lon}
    cfg["observatory"] = {
        **(cfg.get("observatory") or {}),
        **site, "elevation": elevation,
        "name": f"TTN simulator {n}",
        "telescope_serial": telescope_serial,
        "telescope": prof.model,
        "instrument": f"{prof.model} {prof.sensor_name} (simulated)",
        "observer": "",
    }
    cfg["safety"] = {
        **(cfg.get("safety") or {}),
        "enabled": True,
        "observer": dict(site),
        "park_at_dawn": True,
        "heartbeat_interval": 5,
        "disconnect_timeout": 120,
        "reconnect_attempts": 3,
        "reconnect_delay": 2,
    }
    # Everything that would reach outside this machine is off.
    cfg["cloud"] = {"enabled": False, "api_key": "", "node_id": "",
                    "url": "", "realtime_url": "", "upload_images": False,
                    "auto_run_plans": False}
    # A placeholder observer code lets the flow run through to the AAVSO
    # step; dry_run and submit_from_node: false mean the file is only saved
    # in the rig's aavso_submissions folder, never posted.
    cfg["aavso"] = {
        "audit_dir": "aavso_submissions",
        "chart_id": "",
        "observer_code": "XSIMU",
        "username": "", "password": "", "session_cookie": "",
        "dry_run": True,
        # Lets the schedule executor run on dry run (it refuses otherwise,
        # issue #65), so a rig can rehearse a whole scheduled night.
        "rehearsal": True,
        "submit_from_node": False,
        "submit_poor_quality": False,
    }
    cfg["image_watcher"] = {"enabled": False, "watch_path": "", "debounce_delay": 2}
    cfg["commissioning"] = {"enabled": False, "interval_s": 10}
    cfg["pier_cam"] = {**(cfg.get("pier_cam") or {}), "enabled": False}

    phot = dict(cfg.get("photometry") or {})
    phot.pop("target", None)
    phot.update({
        "enabled": True,
        "solver": "astap",
        "astap_path": solver_path,
        "comparison_catalogs": ["file"],
        "comparison_star_file": comparison_file,
        "survey_enabled": False,
        "pixel_scale": round(prof.scale_arcsec, 3),
        "max_exposure_s": min(float(phot.get("max_exposure_s", 30)), prof.max_exposure_s),
        "node_id": f"sim-{n}",
        "target": {"name": "", "ra_deg": None, "dec_deg": None},
    })
    if clear_filter:
        # The node writes the wheel slot into each frame's FILTER card, and
        # photometry measures a frame only in a band its comparison stars
        # are catalogued in. The sim's clear slot is reported in the
        # configured band (CV), as a Seestar owner's config would map it.
        band = str(phot.get("filter_name") or "CV")
        phot["filter_bands"] = {**(phot.get("filter_bands") or {}),
                                clear_filter: band}
    cfg["photometry"] = phot
    cfg["logging"] = {**(cfg.get("logging") or {}), "level": log_level}
    return cfg


def write_solver_script(path: Path, *, seed: int, control_url: str,
                        mag_limit: float, windows: Optional[bool] = None) -> Path:
    """A one-line ``astap`` the NodeAgent can run like the real binary.

    Returns the path actually written: on Windows a ``.cmd`` beside ``path``,
    because Windows cannot start a ``#!/bin/sh`` script as a program and the
    NodeAgent runs the solver directly with ``subprocess.run``.
    """
    if windows is None:
        windows = os.name == "nt"
    args = f"--seed {int(seed)} --mag-limit {mag_limit:g}"
    if windows:
        def cmd_quote(text: str) -> str:
            # Inside a .cmd file only % needs escaping within double quotes.
            return '"' + str(text).replace("%", "%%") + '"'
        path = path.with_suffix(".cmd")
        path.write_text(
            "@echo off\r\n"
            "rem Stand-in for ASTAP: solves against the simulated sky (sim/observatory).\r\n"
            f"set \"PYTHONPATH={str(REPO).replace('%', '%%')};%PYTHONPATH%\"\r\n"
            f"{cmd_quote(sys.executable)} -m sim.observatory.solver {args} "
            f"--control {cmd_quote(control_url)} %*\r\n",
            encoding="utf-8", newline="")
        return path
    path.write_text(
        "#!/bin/sh\n"
        "# Stand-in for ASTAP: solves against the simulated sky (sim/observatory).\n"
        f"PYTHONPATH={shlex.quote(str(REPO))}${{PYTHONPATH:+:$PYTHONPATH}}\n"
        "export PYTHONPATH\n"
        f"exec {shlex.quote(sys.executable)} -m sim.observatory.solver {args} "
        f"--control {shlex.quote(control_url)} \"$@\"\n",
        encoding="utf-8")
    path.chmod(0o755)
    return path


class RigInstance:
    """One simulated Seestar plus the NodeAgent that drives it."""

    def __init__(self, n: int, sim, workdir: Path, node_port: int):
        self.n = n
        self.sim = sim
        self.workdir = workdir
        self.node_port = node_port
        self.process: Optional[subprocess.Popen] = None
        self._log = None

    @property
    def agent_base(self) -> str:
        return f"http://127.0.0.1:{self.node_port}"

    def mcp_env(self) -> dict:
        return {"TELESCOPE_MCP_AGENT_BASE": self.agent_base,
                "TELESCOPE_MCP_ENV": "sim"}

    # --local: telescope tools only, no network account, so a test agent
    # can't attach a simulated node to the member's real cloud account.
    MCP_ARGS = ["-m", "telescope_mcp.local_server", "--local"]

    def mcp_command(self) -> list:
        return [sys.executable, *self.MCP_ARGS]

    def mcp_server_entry(self) -> dict:
        """An ``mcpServers`` entry for Claude Desktop / Claude Code / others."""
        return {"command": sys.executable,
                "args": list(self.MCP_ARGS),
                "cwd": str(REPO),
                "env": {**self.mcp_env(), "PYTHONPATH": str(REPO)}}

    def start_node(self, log_level: str = "INFO") -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO)
               + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")}
        env.pop("TELESCOPE_MCP_AGENT_BASE", None)
        self._log = open(self.workdir / "node.out", "ab")
        self.process = subprocess.Popen(
            [sys.executable, "-m", "src.main_service",
             "--data-dir", str(self.workdir), "--port", str(self.node_port),
             "--no-browser"],
            cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
            stdout=self._log, stderr=subprocess.STDOUT,
            start_new_session=True)

    def node_ready(self) -> bool:
        import urllib.request
        try:
            with urllib.request.urlopen(self.agent_base + "/api/status", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def node_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop_node(self, timeout: float = 15.0) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self._log is not None:
            self._log.close()
            self._log = None

    def tail_log(self, lines: int = 40) -> str:
        """The last lines of the node's console output and of its own log
        file (it writes logs/node_agent.log inside its data directory)."""
        out = []
        for name in ("node.out", "logs/node_agent.log"):
            try:
                text = (self.workdir / name).read_text(errors="replace")
            except OSError:
                continue
            if text.strip():
                out.append(f"--- {name} ---")
                out.extend(text.splitlines()[-lines:])
        return "\n".join(out)

    def describe(self) -> dict:
        return {
            "rig": self.n,
            "seestar": {"name": self.sim.cfg.name, "serial": self.sim.cfg.serial,
                        "alpaca": self.sim.base_url, "host": self.sim.host,
                        "port": self.sim.port,
                        "faults": sorted(self.sim.obs.faults.active())},
            "node_agent": self.agent_base if self.process is not None else None,
            "workdir": str(self.workdir),
            "ground_truth": self.sim.base_url + "/sim/v1/state",
            "faults_api": self.sim.base_url + "/sim/v1/faults",
            "site": {"lat": self.sim.cfg.lat, "lon": self.sim.cfg.lon},
            "mcp": {"command": self.mcp_command(), "env": self.mcp_env()},
        }


class Rig:
    """Start and stop N rigs. Use as a context manager in tests."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.instances: list = []
        self._own_root = False

    def start(self, timeout: float = 90.0) -> "Rig":
        a = self.args
        if a.workdir:
            root = Path(a.workdir).expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
        else:
            root = Path(tempfile.mkdtemp(prefix="ttn_rig_"))
            self._own_root = True
        self.root = root
        lon = obs_cli.resolve_longitude(a.lon)
        a.lon = lon  # every instance, and its NodeAgent, use the same site
        dirs = [root / f"rig{i + 1}" for i in range(a.instances)]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
        # Settle the NodeAgent ports before anything starts listening, so a
        # busy port leaves nothing behind.
        if a.node_port:
            ports = [a.node_port + i for i in range(a.instances)]
            busy = [p for p in ports if _port_in_use(p)]
            if busy:
                raise RuntimeError(
                    f"port {busy[0]} is already in use; pick another --node-port")
        else:
            ports = [free_port() for _ in range(a.instances)]
        servers = obs_cli.build_servers(
            a, comparison_files=[str(d / "sim_comparison_stars.json") for d in dirs])
        try:
            self._configure(servers, dirs, ports)
            if not a.no_node:
                self.wait_ready(timeout)
        except BaseException:
            # Includes Ctrl-C while the NodeAgents boot: they run in their
            # own sessions, so nothing else would stop them.
            started = {id(inst.sim) for inst in self.instances}
            self.stop()
            for srv in servers:
                if id(srv) not in started:
                    srv._httpd.server_close()   # built but never served
            raise
        return self

    def _configure(self, servers: list, dirs: list, ports: list) -> None:
        a = self.args
        base = _base_config()
        for i, (srv, d, port) in enumerate(zip(servers, dirs, ports)):
            srv.start()
            inst = RigInstance(i + 1, srv, d, port)
            self.instances.append(inst)
            solver = write_solver_script(
                d / "astap-sim", seed=srv.cfg.seed, control_url=srv.base_url,
                mag_limit=srv.obs.sky.mag_limit)
            cfg = node_config(
                sim_host="127.0.0.1" if srv.host in ("0.0.0.0", "") else srv.host,
                sim_port=srv.port, lat=srv.cfg.lat, lon=srv.cfg.lon,
                elevation=srv.cfg.elevation, profile=srv.cfg.profile,
                solver_path=str(solver),
                comparison_file=srv.cfg.comparison_file or "",
                n=i + 1, connect=not a.no_connect, log_level=a.log_level,
                base=base, telescope_serial=srv.cfg.serial,
                clear_filter=srv.cfg.filters[srv.cfg.start_filter])
            _write_yaml(d / "config.yaml", cfg)
            if not a.no_node:
                inst.start_node(a.log_level)

    def wait_ready(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        pending = list(self.instances)
        while pending and time.monotonic() < deadline:
            for inst in list(pending):
                if not inst.node_alive():
                    log = inst.tail_log()
                    self.stop()
                    raise RuntimeError(f"NodeAgent {inst.n} exited during start-up:\n{log}")
                if inst.node_ready():
                    pending.remove(inst)
            if pending:
                time.sleep(0.5)
        if pending:
            log = pending[0].tail_log()
            self.stop()
            raise RuntimeError(
                f"NodeAgent {pending[0].n} did not answer within {timeout:.0f} s:\n{log}")

    def stop(self) -> None:
        for inst in self.instances:
            inst.stop_node()
        for inst in self.instances:
            inst.sim.stop()

    def describe(self) -> list:
        return [inst.describe() for inst in self.instances]

    def mcp_config(self) -> dict:
        """``{"mcpServers": {...}}`` with one telescope server per rig."""
        return {"mcpServers": {f"ttn-sim-{inst.n}": inst.mcp_server_entry()
                               for inst in self.instances}}

    def __enter__(self) -> "Rig":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def _write_yaml(path: Path, data: dict) -> None:
    import yaml
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def add_arguments(ap: argparse.ArgumentParser) -> None:
    obs_cli.add_arguments(ap)
    ap.add_argument("--node-port", type=int, default=NODE_PORT,
                    help="NodeAgent port of the first rig (default 5180, so the "
                         "real one on 5173 is never touched); 0 picks free ports")
    ap.add_argument("--workdir", default=None,
                    help="folder for the rigs' configs, logs and FITS "
                         "(default: a new temporary folder)")
    ap.add_argument("--no-node", action="store_true",
                    help="write the NodeAgent configs but start only the "
                         "simulators (to run the NodeAgent yourself)")
    ap.add_argument("--no-connect", action="store_true",
                    help="leave the NodeAgent disconnected, so the agent has to "
                         "find and connect the telescope itself")
    ap.add_argument("--log-level", default="INFO",
                    choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    ap.add_argument("--mcp-config", default=None, metavar="PATH",
                    help="also write an mcpServers JSON file for the rigs here")


def mcp_shell_command(row: dict) -> str:
    """A copy-and-paste shell line that starts one rig's MCP server, quoted
    so a checkout or Python path with spaces still works."""
    env = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in row["mcp"]["env"].items())
    return f"cd {shlex.quote(str(REPO))} && {env} {shlex.join(row['mcp']['command'])}"


def _print_human(rig: Rig) -> None:
    rows = rig.describe()
    first = rig.instances[0].sim
    print(f"[sim rig] {len(rows)} rig(s) at lat {first.cfg.lat}, lon {first.cfg.lon}; "
          f"files under {rig.root}")
    for row in rows:
        s = row["seestar"]
        faults = ", ".join(s["faults"]) or "no faults"
        print(f"\n  rig {row['rig']}: {s['name']} on {s['alpaca']} ({faults})")
        if row["node_agent"]:
            print(f"    NodeAgent   {row['node_agent']}  (log: {row['workdir']}/node.out)")
        else:
            print(f"    NodeAgent   not started; config in {row['workdir']}/config.yaml")
        print(f"    MCP server  {mcp_shell_command(row)}")
        print(f"    truth       {row['ground_truth']}")
    print("\nAAVSO submission is a dry run and the cloud is off on every rig.")
    print("Ctrl-C to stop.", flush=True)


def run(args) -> int:
    if args.list_faults:
        obs_cli.print_catalog()
        return 0
    rig = Rig(args)
    try:
        rig.start()
    except RuntimeError as exc:
        print(f"[sim rig] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130          # start() has already stopped what it started
    try:
        return _serve(rig, args)
    except KeyboardInterrupt:
        return 130
    finally:
        rig.stop()


def _serve(rig: Rig, args) -> int:
    if args.mcp_config:
        Path(args.mcp_config).write_text(json.dumps(rig.mcp_config(), indent=2))
    if args.json:
        print(json.dumps(rig.describe()), flush=True)
    else:
        _print_human(rig)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ValueError, AttributeError):
        pass
    deadline = time.monotonic() + args.duration if args.duration > 0 else None
    while not stop.is_set():
        if deadline is not None and time.monotonic() >= deadline:
            break
        dead = [i for i in rig.instances if i.process is not None and not i.node_alive()]
        if dead:
            print(f"[sim rig] NodeAgent {dead[0].n} stopped:\n{dead[0].tail_log()}",
                  file=sys.stderr)
            break
        stop.wait(1.0)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m sim rig",
        description="Simulated Seestars, each with a real NodeAgent, for AI agents to test against")
    add_arguments(ap)
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
