"""
Tests for ``python -m sim rig`` (sim/observatory/rig.py).

The first group needs only numpy, requests and yaml. The last test starts a
real NodeAgent against the simulated Seestar and runs the nightly flow
through it (connect, slew, expose, plate solve, photometry, AAVSO dry run);
it is skipped where the NodeAgent's own packages are not installed.
"""

import argparse
import json
import math
import os
import subprocess
import time
from datetime import datetime, timezone

import numpy as np
import pytest
import requests

from sim import skymath
from sim.observatory import fits_lite
from sim.observatory import rig as rig_mod

yaml = pytest.importorskip("yaml")


def _args(tmp_path, *extra):
    ap = argparse.ArgumentParser()
    rig_mod.add_arguments(ap)
    return ap.parse_args(["--port", "0", "--node-port", "0",
                          "--workdir", str(tmp_path), *extra])


def _alpaca(base, verb, dev, attr, **params):
    url = f"{base}/api/v1/{dev}/0/{attr}"
    if verb == "GET":
        r = requests.get(url, params=params, timeout=30)
    else:
        r = requests.put(url, data=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    assert body["ErrorNumber"] == 0, body
    return body.get("Value")


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.5)
    return False


def _high_in_the_south(lat, lon, alt=70.0):
    """(ra_hours, dec_deg) on the meridian at ``alt``, right now."""
    lst = skymath.lst_deg(datetime.now(timezone.utc), lon)
    return (lst % 360.0) / 15.0, lat - (90.0 - alt)


# ── Config ────────────────────────────────────────────────────────────────────

def test_node_config_keeps_everything_local_and_dry():
    base = {"cloud": {"enabled": True, "api_key": "secret", "url": "https://x"},
            "aavso": {"observer_code": "REAL", "password": "${AAVSO_PASSWORD}",
                      "submit_url": "https://example.invalid", "dry_run": False},
            "photometry": {"comparison_catalogs": ["aavso", "gaia"], "solver": "astrometry",
                           "target": {"name": "T CrB"}, "survey_enabled": True}}
    cfg = rig_mod.node_config(
        sim_host="127.0.0.1", sim_port=40000, lat=31.5, lon=-99.2, elevation=500,
        profile="seestar_s50", solver_path="/tmp/astap-sim",
        comparison_file="/tmp/c.json", n=2, base=base,
        telescope_serial="SIM-SEESTAR-S50-0002")
    assert cfg["cloud"]["enabled"] is False and not cfg["cloud"]["api_key"]
    # A failed sim connection must never fall back to a real Seestar on the
    # LAN: discovery goes to a dead port, and the saved serial is the sim's.
    assert cfg["alpaca"]["discovery_port"] not in (32227, 0, None)
    assert cfg["observatory"]["telescope_serial"] == "SIM-SEESTAR-S50-0002"
    aavso = cfg["aavso"]
    assert aavso["dry_run"] is True and aavso["submit_from_node"] is False
    # A rehearsal: the schedule executor runs, nothing is posted.
    assert aavso["rehearsal"] is True
    from src.aavso_submission import preflight
    assert preflight(cfg)["ok"] is True
    assert not aavso["password"] and "submit_url" not in aavso
    assert aavso["observer_code"] != "REAL"
    phot = cfg["photometry"]
    assert phot["comparison_catalogs"] == ["file"]
    assert phot["comparison_star_file"] == "/tmp/c.json"
    assert phot["solver"] == "astap" and phot["astap_path"] == "/tmp/astap-sim"
    assert phot["survey_enabled"] is False and not phot["target"]["name"]
    assert phot["pixel_scale"] == pytest.approx(2.393, abs=0.01)
    assert cfg["alpaca"]["default_server"] == {"address": "127.0.0.1", "port": 40000}
    assert cfg["safety"]["observer"] == {"latitude": 31.5, "longitude": -99.2}
    assert cfg["observatory"]["telescope"] == "ZWO Seestar S50"
    assert base["cloud"]["enabled"] is True        # the base is not changed

    loose = rig_mod.node_config(
        sim_host="127.0.0.1", sim_port=40000, lat=0, lon=0, elevation=0,
        profile="seestar_s50", solver_path="s", comparison_file="c", n=1,
        connect=False, base={})
    assert loose["alpaca"]["default_server"]["address"] == ""


def test_repository_config_is_a_usable_base():
    cfg = rig_mod.node_config(
        sim_host="127.0.0.1", sim_port=40000, lat=31.5, lon=-99.2, elevation=500,
        profile="seestar_s50", solver_path="s", comparison_file="c", n=1)
    assert cfg["photometry"]["filter_name"]          # carried over from config.yaml


def test_the_sims_clear_filter_is_measured_in_the_configured_band():
    cfg = rig_mod.node_config(
        sim_host="127.0.0.1", sim_port=40000, lat=31.5, lon=-99.2, elevation=500,
        profile="seestar_s50", solver_path="s", comparison_file="c", n=1,
        clear_filter="IR Cut")
    from src.calibration_identity import resolve_band
    band = cfg["photometry"]["filter_name"]
    assert resolve_band(cfg["photometry"], "IR Cut")[0] == band
    # The light-pollution slot stays unmapped, so it is never reported as CV.
    assert resolve_band(cfg["photometry"], "LP") is None
    assert cfg["cloud"]["enabled"] is False
    assert cfg["aavso"]["dry_run"] is True


# ── Rig without a NodeAgent ───────────────────────────────────────────────────

def test_rig_writes_configs_and_a_working_solver(tmp_path):
    args = _args(tmp_path, "--instances", "2", "--no-node")
    with rig_mod.Rig(args) as rig:
        assert len(rig.instances) == 2
        a, b = rig.instances
        assert a.sim.port != b.sim.port and a.node_port != b.node_port
        assert a.sim.cfg.serial != b.sim.cfg.serial
        cfg = yaml.safe_load((a.workdir / "config.yaml").read_text())
        assert cfg["alpaca"]["default_server"]["port"] == a.sim.port
        assert cfg["photometry"]["astap_path"] == str(a.workdir / "astap-sim")
        assert cfg["photometry"]["filter_bands"]["IR Cut"] == cfg["photometry"]["filter_name"]
        servers = rig.mcp_config()["mcpServers"]
        assert servers["ttn-sim-2"]["env"]["TELESCOPE_MCP_AGENT_BASE"] == b.agent_base
        assert servers["ttn-sim-1"]["env"]["TELESCOPE_MCP_ENV"] == "sim"
        assert "--local" in servers["ttn-sim-1"]["args"]      # no cloud account
        assert a.sim.cfg.serial in (a.workdir / "config.yaml").read_text()
        json.dumps(rig.describe())

        # Point rig 1 somewhere, take a frame, and solve it the way the
        # NodeAgent would: by running the configured "astap".
        base = a.sim.base_url
        for dev in ("telescope", "camera"):
            _alpaca(base, "PUT", dev, "connected", Connected="true")
        ra_h, dec = _high_in_the_south(a.sim.cfg.lat, a.sim.cfg.lon)
        # A goto while parked is refused, and /sim/v1/errors says why.
        refused = requests.put(f"{base}/api/v1/telescope/0/slewtocoordinatesasync",
                               data={"RightAscension": ra_h, "Declination": dec},
                               timeout=30).json()
        assert refused["ErrorNumber"] != 0
        errors = requests.get(base + "/sim/v1/errors", timeout=10).json()["errors"]
        assert errors[-1]["attr"] == "slewtocoordinatesasync"
        assert errors[-1]["number"] == refused["ErrorNumber"]
        _alpaca(base, "PUT", "telescope", "unpark")
        _alpaca(base, "PUT", "telescope", "slewtocoordinatesasync",
                RightAscension=ra_h, Declination=dec)
        assert _wait(lambda: not _alpaca(base, "GET", "telescope", "slewing"), 60)
        _alpaca(base, "PUT", "camera", "startexposure", Duration=5.0, Light="true")
        assert _wait(lambda: _alpaca(base, "GET", "camera", "imageready"), 60)
        img = np.asarray(_alpaca(base, "GET", "camera", "imagearray"), dtype=np.float32)
        path = tmp_path / "frame.fits"
        fits_lite.write_image(str(path), img, {"BAYERPAT": "RGGB", "EXPTIME": 5.0})

        comps = json.loads(open(a.sim.cfg.comparison_file).read())
        assert len(comps) >= 5 and all(c["source"] == "ttn-sim" for c in comps)

        def astap(radius):
            return subprocess.run(
                [str(a.workdir / "astap-sim"), "-f", str(path),
                 "-ra", f"{ra_h:.6f}", "-spd", f"{90 + dec:.4f}",
                 "-r", str(radius), "-update"],
                capture_output=True, text=True, timeout=180, cwd="/")

        out = astap(2)
        assert out.returncode == 0, out.stdout + out.stderr
        _, h = fits_lite.read_image(str(path))
        sep = skymath.angular_separation_deg(h["CRVAL1"], h["CRVAL2"], ra_h * 15.0, dec)
        assert sep * 3600 < 30

        # The solver reads its faults from this rig's simulator.
        requests.post(base + "/sim/v1/faults", json={"enable": "solver_no_solution"},
                      timeout=10).raise_for_status()
        failed = astap(2)
        assert failed.returncode == 1 and "No solution found!" in failed.stdout
        bad = requests.post(base + "/sim/v1/faults", json={"enable": ["no_such_fault"]},
                            timeout=10)
        assert bad.status_code == 400 and bad.json()["unknown"] == ["no_such_fault"]


def test_windows_gets_a_solver_it_can_start(tmp_path, monkeypatch):
    # Windows cannot run a #!/bin/sh file, and the NodeAgent starts the
    # solver directly, so the rig writes a .cmd launcher there.
    monkeypatch.setattr(rig_mod, "REPO", rig_mod.Path(r"C:\Users\me\100% TTN"))
    path = rig_mod.write_solver_script(
        tmp_path / "astap-sim", seed=7, control_url="http://127.0.0.1:4100",
        mag_limit=15.5, windows=True)
    assert path.name == "astap-sim.cmd"
    text = path.read_bytes().decode()
    lines = text.split("\r\n")
    assert lines[0] == "@echo off"
    assert r'set "PYTHONPATH=C:\Users\me\100%% TTN;%PYTHONPATH%"' in lines
    run = lines[3]
    assert "-m sim.observatory.solver --seed 7 --mag-limit 15.5" in run
    assert run.endswith('--control "http://127.0.0.1:4100" %*')


def test_rig_refuses_a_busy_node_port(tmp_path):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy = s.getsockname()[1]
        ap = argparse.ArgumentParser()
        rig_mod.add_arguments(ap)
        args = ap.parse_args(["--port", "0", "--node-port", str(busy),
                              "--workdir", str(tmp_path), "--no-node"])
        rig = rig_mod.Rig(args)
        with pytest.raises(RuntimeError, match="already in use"):
            rig.start()
        assert rig.instances == []          # nothing was started, nothing leaks


def test_ctrl_c_while_nodes_boot_stops_everything(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(rig_mod.RigInstance, "start_node", lambda self, *a, **k: None)
    monkeypatch.setattr(rig_mod.RigInstance, "stop_node",
                        lambda self, *a, **k: stopped.append(self.n))

    def interrupted(self, timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(rig_mod.Rig, "wait_ready", interrupted)
    args = _args(tmp_path, "--instances", "2")
    assert rig_mod.run(args) == 130
    assert sorted(stopped) == [1, 2]
    # The simulators were closed too: their ports accept nothing.
    for d in ("rig1", "rig2"):
        cfg = yaml.safe_load((tmp_path / d / "config.yaml").read_text())
        port = cfg["alpaca"]["default_server"]["port"]
        with pytest.raises(requests.ConnectionError):
            requests.get(f"http://127.0.0.1:{port}/sim/v1/state", timeout=5)


def test_printed_mcp_command_survives_spaces(monkeypatch):
    import shlex
    monkeypatch.setattr(rig_mod, "REPO", rig_mod.Path("/Users/me/My Code/TTN"))
    row = {"mcp": {"env": {"TELESCOPE_MCP_AGENT_BASE": "http://127.0.0.1:5001"},
                   "command": ["/Applications/Py Thon/bin/python3", "-m",
                               "telescope_mcp.local_server", "--local"]}}
    words = shlex.split(rig_mod.mcp_shell_command(row))
    assert words[:3] == ["cd", "/Users/me/My Code/TTN", "&&"]
    assert words[4] == "/Applications/Py Thon/bin/python3"


# ── The whole flow through a real NodeAgent ───────────────────────────────────

def _needs_node_stack():
    for mod in ("flask", "astropy", "photutils"):
        pytest.importorskip(mod)


def _start_node_session(rig, camera_wait_s=30):
    """Connect the rig's first NodeAgent to its simulated Seestar and unpark.

    ``camera_wait_s`` is how long the camera may take to connect: longer for a
    scenario that keeps it down, which the node's supervisor retries on a
    30 s, 60 s, 120 s backoff.

    Returns a small namespace of helpers the flow tests share.
    """
    inst = rig.instances[0]
    node, sim = inst.agent_base, inst.sim.base_url
    log = inst.tail_log

    def status():
        return requests.get(node + "/api/status", timeout=10).json()

    # The supervisor connects to the configured server by itself; connect
    # explicitly if it has not got there yet.
    if not _wait(lambda: (status().get("telescope") or {}).get("connected"), 20):
        r = requests.post(node + "/api/connect",
                          json={"host": "127.0.0.1", "port": inst.sim.port},
                          timeout=60)
        assert r.status_code < 400, r.text + "\n" + log()
    assert _wait(lambda: (status().get("camera") or {}).get("connected"),
                 camera_wait_s), log()
    requests.post(node + "/api/standdown/rearm",
                  json={"enable_auto_run": False, "reason": "sim-rig-test"}, timeout=10)

    # The simulated Seestar starts parked, like a real one in the morning,
    # and refuses a goto until it is unparked.
    if _alpaca(sim, "GET", "telescope", "atpark"):
        r = requests.post(node + "/api/telescope/unpark", json={}, timeout=30)
        assert r.status_code < 400, r.text + "\n" + log()
        assert _wait(lambda: not _alpaca(sim, "GET", "telescope", "atpark"), 30), log()
    return argparse.Namespace(inst=inst, node=node, sim=sim, log=log, status=status)


def _measure_at(s, ra_h, dec):
    """Slew, expose 10 s on the planted variable, and photometer the frame.

    Returns (result, var, mag_now, diag): the node's full photometry result,
    the simulator's variable, its true magnitude, and what a failure message
    needs to explain itself.
    """
    node, sim, log, status = s.node, s.sim, s.log, s.status

    def sim_errors():
        return requests.get(sim + "/sim/v1/errors", timeout=10).json()["errors"][-5:]

    r = requests.post(node + "/api/slew", json={"ra": ra_h, "dec": dec}, timeout=120)
    assert r.status_code < 400, f"{r.text}\n{sim_errors()}\n{log(80)}"
    assert _wait(lambda: not _alpaca(sim, "GET", "telescope", "slewing"), 60)
    truth = requests.get(sim + "/sim/v1/state", timeout=10).json()
    assert truth["mount"]["true_error_deg"] < 0.01
    var = min(truth["variables"],
              key=lambda v: skymath.angular_separation_deg(
                  v["ra_deg"], v["dec_deg"], ra_h * 15.0, dec))

    before = (requests.get(node + "/api/photometry", timeout=10).json()
              .get("last_result") or {}).get("fits_file")
    r = requests.post(node + "/api/camera/expose",
                      json={"seconds": 10, "target_name": var["name"]}, timeout=60)
    assert r.status_code < 400, r.text + "\n" + log()
    req_id = r.json().get("request_id")
    mount_at_expose = requests.get(sim + "/sim/v1/state", timeout=10).json()["mount"]

    def exposure():
        last = (status().get("camera") or {}).get("last_exposure") or {}
        return last if last.get("request_id") == req_id and last.get("done") else None

    assert _wait(exposure, 90), log()
    last = exposure()
    assert not last.get("error") and last.get("fits_written"), last
    fits_path = last["fits_written"][0]
    # The NodeAgent reports paths relative to its working directory, which
    # main_service sets to its --data-dir: the instance's work directory.
    local_path = fits_path if os.path.isabs(fits_path) else str(s.inst.workdir / fits_path)
    try:
        header = fits_lite.header_dict(fits_lite.read_header(local_path)[0])
    except OSError as exc:
        header = {"unreadable": str(exc)}

    r = requests.post(node + "/api/photometry/enqueue",
                      json={"path": fits_path, "target_name": var["name"]}, timeout=30)
    assert r.status_code < 400, r.text

    def outcome():
        phot = requests.get(node + "/api/photometry", timeout=10).json()
        res = phot.get("last_result") or {}
        if res.get("fits_file") == os.path.basename(fits_path) != before:
            return res
        rej = (status().get("photometry") or {}).get("last_rejection")
        if rej and rej.get("fits_file") == os.path.basename(fits_path):
            return {"rejection": rej}
        return None

    assert _wait(outcome, 300), log(80)
    result = outcome()
    assert "rejection" not in result, (
        f"photometry rejected the frame: {result['rejection']}\n{log(80)}")
    truth = requests.get(sim + "/sim/v1/state", timeout=10).json()
    mag_now = next(v["mag_now"] for v in truth["variables"] if v["name"] == var["name"])
    prov = result.get("provenance") or {}
    comps = prov.get("comparison_stars") or []
    diag = {
        "field": (round(ra_h, 4), round(dec, 3)),
        "variable": {k: var.get(k) for k in ("name", "ra_deg", "dec_deg", "mean_mag",
                                              "amplitude")},
        "mag_now": mag_now,
        "measured": {k: result.get(k) for k in (
            "magnitude", "uncertainty", "snr", "fwhm", "zero_point", "zp_scatter",
            "comparison_stars", "quality_flag", "quality_reasons", "ra_deg", "dec_deg",
            "instrumental_magnitude", "filter")},
        "target_offset_arcsec": round(3600.0 * skymath.angular_separation_deg(
            float(result.get("ra_deg") or 0), float(result.get("dec_deg") or 0),
            var["ra_deg"], var["dec_deg"]), 1),
        "header_radec": (header.get("RA"), header.get("DEC"), header.get("OBJECT"),
                         header.get("FILTER")),
        "mount_at_expose": {k: mount_at_expose.get(k) for k in (
            "reported", "true", "target", "true_error_deg", "slewing")},
        "provenance": {k: prov.get(k) for k in (
            "wcs_source", "astap_message", "target_xy_px", "target_peak_adu",
            "target_blended", "target_saturated", "aperture_px", "fwhm_px",
            "sky_median_adu", "sky_std_adu", "n_comp_candidates", "n_comp_in_field",
            "n_comp_used")},
        "comps": [{k: c.get(k) for k in ("cat_mag", "zp", "used", "reject_reason",
                                          "x_px", "y_px", "flux")} for c in comps[:25]],
    }
    return result, var, mag_now, diag


def test_nightly_flow_through_a_real_node_agent(tmp_path):
    _needs_node_stack()
    args = _args(tmp_path, "--log-level", "INFO")
    with rig_mod.Rig(args) as rig:
        s = _start_node_session(rig)
        inst, log = s.inst, s.log
        ra_h, dec = _high_in_the_south(inst.sim.cfg.lat, inst.sim.cfg.lon)
        measured, var, mag_now, diag = _measure_at(s, ra_h, dec)
        assert measured["target_name"] == var["name"]
        assert math.isfinite(measured["magnitude"])
        assert abs(measured["magnitude"] - mag_now) < 0.3, (
            json.dumps(diag, indent=1, default=str) + "\n" + log(120))

        # AAVSO is a dry run: the file is saved in the rig, nothing is sent.
        if measured.get("quality_flag") != "poor":
            files = list((inst.workdir / "aavso_submissions").rglob("*.txt"))
            assert _wait(lambda: list((inst.workdir / "aavso_submissions").rglob("*.txt")), 30) \
                or files, log()
