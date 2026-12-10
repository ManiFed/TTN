"""Two agents share one simulated Seestar through a real NodeAgent.

The plan for the real telescope is one agent testing in the evening and
another after midnight, both through the Telescope Net MCP. This starts the
simulator rig (``python -m sim rig``) and drives its NodeAgent with two MCP
clients that name themselves differently, the way the two agents will:

* the first one to drive holds the scope, and the other's commands are
  refused with a message that names it, while the scope stays where it is;
* the refused agent can still read status;
* a release hands the scope over, and so does the lock running out;
* two agents that start at the same moment get one winner.

It needs the NodeAgent's own packages (flask, astropy, photutils), so it is
skipped where they are not installed and runs in CI.
"""

import argparse
import threading
import time
from datetime import datetime, timezone

import pytest
import requests

from sim import skymath
from sim.observatory import rig as rig_mod

pytest.importorskip("yaml")


def _needs_node_stack():
    for mod in ("flask", "astropy", "photutils"):
        pytest.importorskip(mod)


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.5)
    return False


def _sky(lat, lon, alt, ha_hours=0.0):
    """(ra_hours, dec_deg) at ``alt`` on the meridian, ``ha_hours`` west of it."""
    lst = skymath.lst_deg(datetime.now(timezone.utc), lon)
    return ((lst / 15.0 - ha_hours) % 24.0), lat - (90.0 - alt)


def test_two_agents_take_turns_on_one_scope(tmp_path):
    _needs_node_stack()
    from telescope_mcp.client import AgentClient, ApiError

    ap = argparse.ArgumentParser()
    rig_mod.add_arguments(ap)
    args = ap.parse_args(["--port", "0", "--node-port", "0",
                          "--workdir", str(tmp_path), "--log-level", "INFO"])
    with rig_mod.Rig(args) as rig:
        inst = rig.instances[0]
        node, sim = inst.agent_base, inst.sim.base_url
        log = inst.tail_log
        grok = AgentClient(node, client_id="grok")
        claude = AgentClient(node, client_id="claude")

        def mount():
            return requests.get(sim + "/sim/v1/state", timeout=10).json()["mount"]

        def lock_status():
            return requests.get(node + "/api/control", timeout=10).json()

        # ── Grok starts the night and takes the scope ───────────────────────
        if not _wait(lambda: (grok.get("/api/status").get("telescope") or {})
                     .get("connected"), 20):
            grok.post("/api/connect", {"host": "127.0.0.1", "port": inst.sim.port},
                      timeout=60)
        assert _wait(lambda: (grok.get("/api/status").get("camera") or {})
                     .get("connected"), 30), log()
        taken = grok.post("/api/control/acquire", {"label": "evening test"})
        assert taken["control_lock"]["holder"] == "grok"
        grok.post("/api/standdown/rearm",
                  {"enable_auto_run": False, "reason": "control-lock test"})
        if mount()["at_park"]:
            grok.post("/api/telescope/unpark", timeout=60)
            assert _wait(lambda: not mount()["at_park"], 30), log()

        lat, lon = inst.sim.cfg.lat, inst.sim.cfg.lon
        ra1, dec1 = _sky(lat, lon, 70.0)
        grok.post("/api/slew", {"ra": ra1, "dec": dec1}, timeout=120)
        assert _wait(lambda: not mount()["slewing"], 60), log()
        here = mount()["target"]

        # ── Claude is refused, by name, and the scope does not move ─────────
        ra2, dec2 = _sky(lat, lon, 55.0, ha_hours=1.5)
        for path, body in (("/api/slew", {"ra": ra2, "dec": dec2}),
                           ("/api/camera/expose", {"seconds": 2}),
                           ("/api/telescope/tracking", {"enabled": False})):
            with pytest.raises(ApiError) as refused:
                claude.post(path, body, timeout=30)
            assert refused.value.status == 423, (path, refused.value.message)
            assert "'grok' (evening test)" in refused.value.message
            assert "Nothing was sent to the telescope" in refused.value.message
        assert mount()["target"] == here and not mount()["slewing"]
        commanded = grok.get("/api/status").get("last_commanded_slew") or {}
        assert commanded.get("ra") == pytest.approx(ra1, abs=1e-6), commanded
        with pytest.raises(ApiError) as refused:
            claude.post("/api/control/acquire", {})
        assert refused.value.status == 423
        # A client that does not name itself is refused too.
        anon = requests.post(node + "/api/slew", json={"ra": ra2, "dec": dec2}, timeout=30)
        assert anon.status_code == 423 and "X-Telescope-Client" in anon.json()["error"]

        # Reading still works for Claude, and says who is driving.
        st = claude.get("/api/status")
        assert st["control_lock"]["holder"] == "grok"
        assert st["control_lock"]["you_hold_it"] is False
        assert claude.get("/api/control")["holder"] == "grok"

        # Grok keeps working: its own exposure goes through.
        shot = grok.post("/api/camera/expose", {"seconds": 2}, timeout=60)
        req_id = shot.get("request_id")

        def exposure_done():
            last = (grok.get("/api/status").get("camera") or {}).get("last_exposure") or {}
            return last if last.get("request_id") == req_id and last.get("done") else None

        assert _wait(exposure_done, 90), log()
        assert not exposure_done().get("error"), exposure_done()

        # ── Grok hands over; Claude drives; now Grok is the one refused ─────
        released = grok.post("/api/control/release", {})
        assert released["released"] and released["previous_holder"] == "grok"
        claude.post("/api/slew", {"ra": ra2, "dec": dec2}, timeout=120)
        assert lock_status()["holder"] == "claude"
        # The node took Claude's goto and sent it on to the mount.
        commanded = claude.get("/api/status").get("last_commanded_slew") or {}
        assert commanded.get("label") == "api_slew", commanded
        assert commanded.get("ra") == pytest.approx(ra2, abs=1e-6), (commanded, mount())
        assert commanded.get("dec") == pytest.approx(dec2, abs=1e-6), (commanded, mount())
        assert _wait(lambda: not mount()["slewing"], 60), log()
        # DIAGNOSTIC (temporary): watch the sim mount's own target for a while
        # after Claude's goto and dump what moved it.
        import json as _json, warnings as _warnings
        seen = []
        for _ in range(20):
            seen.append((round(time.time(), 2), mount()["target"], mount()["slewing"]))
            time.sleep(1.0)
        hist = [(round(t, 2), ev, d) for (t, ev, d) in list(inst.sim.obs.mount.history)[-40:]]
        dump = {"ra1": ra1, "dec1": dec1, "ra2": ra2, "dec2": dec2,
                "here": here, "seen": seen, "mount_history": hist,
                "sim_events": inst.sim.obs.events[-40:]}
        _warnings.warn("GOTO DIAG " + _json.dumps(dump, default=str)
                       + "\nNODE LOG\n" + log(250))
        tgt = mount()["target"]
        assert tgt["ra_hours"] == pytest.approx(ra2, abs=1e-4), _json.dumps(dump, default=str)
        assert tgt["dec_deg"] == pytest.approx(dec2, abs=1e-4), _json.dumps(dump, default=str)
        with pytest.raises(ApiError) as refused:
            grok.post("/api/slew", {"ra": ra1, "dec": dec1}, timeout=30)
        assert refused.value.status == 423 and "'claude'" in refused.value.message

        # ── An agent that goes quiet loses the lock by itself ───────────────
        claude.post("/api/control/acquire", {"ttl_s": 5, "label": "short"})
        with pytest.raises(ApiError):
            grok.post("/api/slew", {"ra": ra1, "dec": dec1}, timeout=30)
        time.sleep(6)
        grok.post("/api/slew", {"ra": ra1, "dec": dec1}, timeout=120)
        assert _wait(lambda: not mount()["slewing"], 60), log()
        st = lock_status()
        assert st["holder"] == "grok"
        assert st["last_event"]["event"] == "taken"

        # A stop from the agent that does not hold the lock still works.
        claude.post("/api/camera/abort", timeout=30)
        assert lock_status()["holder"] == "grok"
        grok.post("/api/control/release", {})

        # ── Both reach for a free scope at once: one wins ───────────────────
        start = threading.Barrier(2)
        outcome = {}

        def go(name, client, ra, dec):
            start.wait()
            try:
                client.post("/api/slew", {"ra": ra, "dec": dec}, timeout=120)
                outcome[name] = "drove"
            except ApiError as exc:
                outcome[name] = exc.status

        threads = [threading.Thread(target=go, args=("grok", grok, ra1, dec1)),
                   threading.Thread(target=go, args=("claude", claude, ra2, dec2))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(150)
        assert sorted(outcome.values(), key=str) == [423, "drove"], (outcome, log(60))
        winner = next(n for n, v in outcome.items() if v == "drove")
        assert lock_status()["holder"] == winner
