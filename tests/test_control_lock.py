"""The NodeAgent control lock: one client drives the scope at a time.

The first group tests src/control_lock.py on its own, with a fake clock. The
second goes through the Flask app (skipped where flask is not installed), and
the last checks the MCP side: the header it sends and the tools that wrap the
lock.
"""

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from src import control_lock as cl


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _lock(ttl=60.0):
    clock = Clock()
    lock = cl.ControlLock(ttl_s=ttl, monotonic=clock, wall=lambda: 1_765_000_000 + clock.t)
    return lock, clock


# ── The lock itself ───────────────────────────────────────────────────────────

def test_reads_always_pass_and_never_take_the_lock():
    lock, _ = _lock()
    assert lock.check("GET", "/api/status", "grok") is None
    assert lock.holder() is None
    lock.acquire("grok")
    assert lock.check("GET", "/api/status", "claude") is None
    assert lock.check("GET", "/api/status", "") is None


def test_first_command_from_a_named_client_takes_the_lock():
    lock, _ = _lock()
    assert lock.check("POST", "/api/slew", "grok") is None
    st = lock.status("grok")
    assert st["held"] and st["holder"] == "grok" and st["you_hold_it"]
    assert st["taken_by"] == "POST /api/slew"


def test_unnamed_client_drives_a_free_scope_but_never_holds_it():
    lock, _ = _lock()
    assert lock.check("POST", "/api/slew", "") is None
    assert lock.holder() is None


def test_another_client_is_refused_with_the_holders_name():
    lock, _ = _lock()
    lock.acquire("grok", label="nightly test")
    refusal = lock.check("POST", "/api/camera/expose", "claude")
    assert refusal is not None
    assert refusal["code"] == "control_locked"
    assert "'grok' (nightly test)" in refusal["error"]
    assert "POST /api/camera/expose" in refusal["error"]
    assert "Nothing was sent to the telescope" in refusal["error"]
    assert refusal["control_lock"]["holder"] == "grok"
    assert refusal["control_lock"]["you_hold_it"] is False
    # An unnamed caller is refused too, and told how to name itself.
    anon = lock.check("POST", "/api/slew", "")
    assert anon is not None and cl.CLIENT_HEADER in anon["error"]
    assert lock.holder() == "grok"


def test_trailing_slash_and_case_do_not_open_a_way_round():
    lock, _ = _lock()
    lock.acquire("grok")
    assert lock.check("post", "/api/slew/", "claude") is not None


def test_stops_are_open_to_everyone():
    lock, _ = _lock()
    lock.acquire("grok")
    for method, path in sorted(cl.SAFETY_ROUTES):
        assert lock.check(method, path, "claude") is None, (method, path)
        assert lock.check(method, path, "") is None, (method, path)
    assert lock.holder() == "grok"
    # Unpark and open are not stops.
    assert lock.check("POST", "/api/telescope/unpark", "claude") is not None
    assert lock.check("POST", "/api/arm/open", "claude") is not None
    assert lock.check("POST", "/api/standdown/rearm", "claude") is not None


def test_the_lock_runs_out_when_its_holder_goes_quiet():
    lock, clock = _lock(ttl=60)
    lock.check("POST", "/api/slew", "grok")
    clock.t += 59
    assert lock.check("POST", "/api/slew", "claude") is not None
    clock.t += 2
    assert lock.check("POST", "/api/slew", "claude") is None
    st = lock.status()
    assert st["holder"] == "claude"


def test_status_polls_from_the_holder_keep_it():
    lock, clock = _lock(ttl=60)
    lock.check("POST", "/api/schedule/run", "grok")
    for _ in range(10):
        clock.t += 50
        assert lock.check("GET", "/api/schedule/status", "grok") is None
    assert lock.holder() == "grok"
    # Someone else's polls do not.
    clock.t += 50
    lock.check("GET", "/api/status", "claude")
    clock.t += 20
    assert lock.holder() is None
    assert lock.status()["last_event"]["event"] == "expired"


def test_polling_the_lock_route_keeps_the_holders_lock():
    # node_control_lock polls GET /api/control; that has to count as the
    # holder still being there, like any other request it makes.
    lock, clock = _lock(ttl=60)
    lock.check("POST", "/api/slew", "grok")
    for _ in range(5):
        clock.t += 50
        assert lock.check("GET", "/api/control", "grok") is None
    assert lock.holder() == "grok"
    assert lock.check("POST", "/api/slew", "claude") is not None
    # Another client reading the lock does not keep it alive.
    clock.t += 50
    assert lock.check("GET", "/api/control", "claude") is None
    clock.t += 20
    assert lock.holder() is None


def test_acquire_renews_for_the_holder_and_refuses_others():
    lock, clock = _lock(ttl=60)
    ok, body = lock.acquire("grok", ttl_s=3600, label="run")
    assert ok and body["control_lock"]["ttl_s"] == 3600
    clock.t += 3000
    ok, body = lock.acquire("claude")
    assert not ok and body["control_lock"]["holder"] == "grok"
    ok, _ = lock.acquire("grok")         # renew, back to the default ttl
    assert ok and lock.status()["ttl_s"] == 60
    ok, body = lock.acquire("")
    assert not ok and body["code"] == "client_required"


def test_reset_frees_the_lock_and_forgets_the_last_event():
    lock, _ = _lock()
    lock.check("POST", "/api/slew", "grok")
    assert "last_event" in lock.status()
    lock.reset()
    assert lock.holder() is None
    assert "last_event" not in lock.status()
    assert lock.check("POST", "/api/slew", "claude") is None
    assert lock.holder() == "claude"


def test_ttl_is_clamped():
    assert cl.clamp_ttl(0) == cl.MIN_TTL_S
    assert cl.clamp_ttl(10 ** 9) == cl.MAX_TTL_S
    assert cl.clamp_ttl("nonsense", 120) == 120
    assert cl.clamp_ttl(float("nan"), 120) == 120


def test_only_the_holder_releases_unless_forced():
    lock, _ = _lock()
    lock.acquire("grok")
    ok, body = lock.release("claude")
    assert not ok and "Only 'grok'" in body["error"]
    assert lock.holder() == "grok"
    ok, body = lock.release("grok")
    assert ok and body["released"] and body["previous_holder"] == "grok"
    assert lock.holder() is None
    assert lock.status()["last_event"]["event"] == "released"

    lock.acquire("grok")
    ok, body = lock.release("", force=True, reason="person at the scope")
    assert ok and body["previous_holder"] == "grok"
    ev = lock.status()["last_event"]
    assert ev["event"] == "forced" and ev["reason"] == "person at the scope"
    # Releasing a free lock is fine and says nothing was released.
    ok, body = lock.release("claude")
    assert ok and body["released"] is False


def test_disabled_lock_lets_everything_through():
    lock, _ = _lock()
    lock.acquire("grok")
    lock.configure({"enabled": False, "ttl_s": 120})
    assert lock.default_ttl_s == 120
    assert lock.check("POST", "/api/slew", "claude") is None
    lock.configure(None)
    assert lock.enabled and lock.default_ttl_s == cl.DEFAULT_TTL_S


def test_client_names_are_checked():
    assert cl.normalise_client("  grok ") == "grok"
    assert cl.normalise_client(None) == ""
    assert cl.normalise_client("claude-code@mac-mini") == "claude-code@mac-mini"
    for bad in ("-x", "a" * 65, "evil\nheader", "<script>"):
        with pytest.raises(cl.InvalidClient):
            cl.normalise_client(bad)


def test_two_clients_racing_for_a_free_lock_get_one_winner():
    lock, _ = _lock()
    start = threading.Barrier(8)
    results = {}

    def go(name):
        start.wait()
        results[name] = lock.check("POST", "/api/slew", name) is None

    threads = [threading.Thread(target=go, args=(f"agent{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [n for n, ok in results.items() if ok]
    assert winners == [lock.holder()]


# ── Through the NodeAgent's Flask app ─────────────────────────────────────────

@pytest.fixture
def node():
    pytest.importorskip("flask")
    pytest.importorskip("astropy")
    import src.dashboard as dash
    lock = cl.ControlLock(ttl_s=600)
    original = dash._control_lock
    dash._control_lock = lock
    try:
        yield dash, dash.app.test_client(), lock
    finally:
        dash._control_lock = original


def _as(name):
    return {cl.CLIENT_HEADER: name} if name else {}


def test_node_refuses_a_second_driver_with_423(node):
    dash, client, lock = node
    lock.acquire("grok", label="nightly")
    # The slew handler must not run at all: patch it to explode if it does.
    called = MagicMock(side_effect=AssertionError("handler ran"))
    view = dash.app.view_functions["api_slew"]
    dash.app.view_functions["api_slew"] = called
    try:
        r = client.post("/api/slew", json={"ra": 1, "dec": 2}, headers=_as("claude"))
    finally:
        dash.app.view_functions["api_slew"] = view
    assert r.status_code == 423
    body = r.get_json()
    assert body["code"] == "control_locked" and "'grok' (nightly)" in body["error"]
    assert not called.called
    # Status still works for the refused client, and shows the holder.
    st = client.get("/api/status", headers=_as("claude")).get_json()
    assert st["control_lock"]["holder"] == "grok"
    assert st["control_lock"]["you_hold_it"] is False


def test_node_lock_routes(node):
    _, client, lock = node
    r = client.post("/api/control/acquire", json={"ttl_s": 120, "label": "dawn run"},
                    headers=_as("claude"))
    assert r.status_code == 200 and r.get_json()["control_lock"]["holder"] == "claude"
    r = client.post("/api/control/acquire", json={}, headers=_as("grok"))
    assert r.status_code == 423 and "'claude' (dawn run)" in r.get_json()["error"]
    r = client.post("/api/control/acquire", json={})
    assert r.status_code == 400
    r = client.get("/api/control", headers=_as("grok"))
    assert r.get_json()["holder"] == "claude"
    r = client.post("/api/control/release", json={}, headers=_as("grok"))
    assert r.status_code == 409
    r = client.post("/api/control/release", json={"force": True, "reason": "test"},
                    headers=_as("grok"))
    assert r.status_code == 200 and r.get_json()["previous_holder"] == "claude"
    assert lock.holder() is None


def test_node_rejects_a_malformed_client_name(node):
    _, client, _ = node
    r = client.get("/api/control", headers=_as("<bad>"))
    assert r.status_code == 400 and r.get_json()["code"] == "bad_client"
    assert r.get_json()["error"] == cl.INVALID_CLIENT_MESSAGE
    r = client.post("/api/slew", json={}, headers=_as("<bad>"))
    assert r.status_code == 400


def test_node_lets_a_stop_through_while_locked(node):
    dash, client, lock = node
    lock.acquire("grok")
    view = dash.app.view_functions["api_abort_exposure"]
    dash.app.view_functions["api_abort_exposure"] = lambda: ({"ok": True}, 200)
    try:
        r = client.post("/api/camera/abort", headers=_as("claude"))
    finally:
        dash.app.view_functions["api_abort_exposure"] = view
    assert r.status_code == 200
    assert lock.holder() == "grok"


# ── The MCP side ──────────────────────────────────────────────────────────────

def test_agent_client_names_itself(monkeypatch):
    from telescope_mcp.client import CLIENT_HEADER, AgentClient
    assert CLIENT_HEADER == cl.CLIENT_HEADER
    monkeypatch.setenv("TELESCOPE_MCP_CLIENT_ID", "grok")
    assert AgentClient("http://127.0.0.1:1")._session.headers[CLIENT_HEADER] == "grok"
    assert AgentClient("http://127.0.0.1:1", client_id="claude").client_id == "claude"
    monkeypatch.delenv("TELESCOPE_MCP_CLIENT_ID")
    import os
    assert AgentClient("http://127.0.0.1:1").client_id == f"mcp-{os.getpid()}"
    cl.normalise_client(AgentClient("http://127.0.0.1:1").client_id)   # valid


def _tools(agent):
    from telescope_mcp.local_server import build_server
    server = build_server(agent=agent, with_cloud=False)
    return server


def _call(server, name, **args):
    return asyncio.run(server.call_tool(name, args))


def test_mcp_lock_tools(monkeypatch):
    from telescope_mcp.client import AgentClient
    from telescope_mcp.guard import GuardError
    agent = MagicMock(spec=AgentClient)
    agent.get.return_value = {"held": False}
    agent.post.return_value = {"ok": True}
    server = _tools(agent)
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"node_control_lock", "node_take_control", "node_release_control"} <= names

    _call(server, "node_control_lock")
    agent.get.assert_called_with("/api/control")
    _call(server, "node_take_control", minutes=30, label="dawn run")
    agent.post.assert_called_with("/api/control/acquire",
                                  {"ttl_s": 1800.0, "label": "dawn run"})
    _call(server, "node_release_control")
    agent.post.assert_called_with("/api/control/release",
                                  {"force": False, "reason": ""})
    agent.post.reset_mock()
    with pytest.raises(Exception) as exc:
        _call(server, "node_release_control", force=True)
    assert "confirm" in str(exc.value)
    assert not agent.post.called
    _call(server, "node_release_control", force=True, reason="asked", confirm=True)
    agent.post.assert_called_with("/api/control/release",
                                  {"force": True, "reason": "asked"})
    assert GuardError  # imported for the failure path's type
