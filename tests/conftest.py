"""Shared pytest setup."""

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
