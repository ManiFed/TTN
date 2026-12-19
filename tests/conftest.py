"""Shared pytest setup."""

import os
import sys

import pytest


@pytest.fixture(autouse=True)
def _free_control_lock():
    """Start every test with the NodeAgent control lock free.

    The lock is process-global, like the scope it guards. A test that drives
    an in-process NodeAgent through the MCP client names itself and takes the
    lock, which would otherwise make every later test's unnamed requests get
    423 until the lock ran out. Only touches the module if a test already
    imported it.
    """
    dash = sys.modules.get("src.dashboard")
    lock = getattr(dash, "_control_lock", None) if dash is not None else None
    if lock is not None and hasattr(lock, "reset"):
        lock.reset()
    yield


@pytest.fixture(autouse=True)
def _clear_schedule_abort_latch():
    """Start every test with no schedule abort held (issue #259).

    ``/api/schedule/abort`` holds cloud plans and interrupts until the next
    local noon; left set, it would make later tests' plans look refused.
    Only touches the module if a test already imported it.
    """
    dash = sys.modules.get("src.dashboard")
    clear = getattr(dash, "_clear_sched_abort_latch", None) if dash is not None else None
    if clear is not None:
        clear("test reset")
    yield


@pytest.fixture(autouse=True)
def _stop_leftover_poller():
    """Stop the NodeAgent's background device poller when a test leaves it running.

    Connecting (the in-process MCP end-to-end tests do) starts a daemon
    thread that reads the module-global ``_tel``/``_cam`` every second for
    the rest of the process. A later test that patches one of those with a
    MagicMock then has the mock's return values written into ``_state``,
    where they stay and make ``/api/status`` fail to serialise in unrelated
    tests further on. Which tests break depends on when a tick lands, so the
    failures come and go. Only touches the module if a test already
    imported it.
    """
    yield
    dash = sys.modules.get("src.dashboard")
    thread = getattr(dash, "_poller_thread", None) if dash is not None else None
    if thread is not None and thread.is_alive():
        dash._poller_stop.set()
        # A hung device call can take its full HTTP timeout, as in _start_poller.
        thread.join(timeout=15)


@pytest.fixture(autouse=True)
def _clear_lost_links():
    """Start every test with no device marked unreachable.

    ``_link_lost`` is process-global and a live stack or schedule now waits
    for a lost link (issue #266), so a device marked lost by an earlier
    test's poller would make a later stack sit for minutes. Only touches the
    module if a test already imported it.
    """
    dash = sys.modules.get("src.dashboard")
    if dash is not None and hasattr(dash, "_link_lost"):
        dash._link_lost.clear()
        getattr(dash, "_link_lost_since", {}).clear()
    yield


def pytest_terminal_summary(terminalreporter):
    """Name failing tests in GitHub's annotations, which are readable without
    signing in (the job log is not)."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    for report in (terminalreporter.stats.get("failed", [])
                   + terminalreporter.stats.get("error", [])):
        crash = getattr(report.longrepr, "reprcrash", None)
        message = str(getattr(crash, "message", ""))[:500].replace("%", "%25")
        terminalreporter.write_line(
            f"::error title={report.nodeid}::{message.replace(chr(10), '%0A')}")
