"""Where the macOS node agent is installed, wherever that is.

New installs go to the member's own `~/Applications` (no administrator
password: see build/macos/postinstall.sh). Older installs live in
`/Applications`, and a member who could not get past an admin prompt may have
unpacked a copy into `~/Applications` by hand (issue #256). Anything that has to
launch or point at the agent -- the Claude MCP configs, the LaunchAgent, the
doctor, the uninstaller -- asks here instead of hard-coding one path.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from src import app_version

APP_NAME = "TelescopeNetNode.app"
EXECUTABLE = "Contents/MacOS/TelescopeNetNode"
SYSTEM_APPLICATIONS = Path("/Applications")


def user_applications() -> Path:
    return Path.home() / "Applications"


def candidates() -> list[Path]:
    """Install locations in preference order: the member's own folder first."""
    return [user_applications() / APP_NAME, SYSTEM_APPLICATIONS / APP_NAME]


def executable(app: Path) -> Path:
    return app / EXECUTABLE


def launchable(app: Optional[Path]) -> bool:
    return bool(app) and executable(app).is_file()


def installed_app(running: Optional[Path] = None) -> Optional[Path]:
    """The app the configs should point at.

    The running bundle when this is the packaged agent (whatever it is called
    and wherever it sits), otherwise the first launchable standard location.
    """
    if running is None and getattr(sys, "frozen", False):
        running = app_version.bundle_path()
    if launchable(running):
        return running
    return next((app for app in candidates() if launchable(app)), None)


def installed_executable(running: Optional[Path] = None) -> Optional[Path]:
    app = installed_app(running)
    return executable(app) if app else None


def stale_system_copy(running: Optional[Path] = None) -> Optional[Path]:
    """An old /Applications copy that is no longer the one in use, if any.

    After a move to ~/Applications the old bundle may stay behind: removing it
    needs write access to /Applications, which a standard (non-admin) account
    does not have. It is harmless -- nothing launches it any more -- but worth
    naming so the member can drag it to the Trash when convenient.
    """
    current = installed_app(running)
    old = SYSTEM_APPLICATIONS / APP_NAME
    if current is None or not old.exists():
        return None
    try:
        if old.resolve() == current.resolve():
            return None
    except OSError:
        return None
    return old


def can_remove(path: Path) -> bool:
    """Whether this account can delete `path` without an admin password."""
    parent = path.parent
    return os.access(parent, os.W_OK | os.X_OK)
