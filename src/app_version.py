"""The running node agent's own version and app bundle location.

A packaged agent reads CFBundleShortVersionString from its own Info.plist
once, at startup, which build_dmg.sh stamps with the release tag. A source
checkout reports "dev" and never self-updates.
"""

from __future__ import annotations

import plistlib
import re
import sys
from pathlib import Path
from typing import Optional

DEV_VERSION = "dev"


def bundle_path(executable: Optional[str] = None) -> Optional[Path]:
    """The enclosing .app bundle of a frozen executable, else None.

    PyInstaller puts the binary at Foo.app/Contents/MacOS/Foo.
    """
    if executable is None:
        if not getattr(sys, "frozen", False):
            return None
        executable = sys.executable
    exe = Path(executable).resolve()
    if exe.parent.name == "MacOS" and exe.parent.parent.name == "Contents":
        app = exe.parent.parent.parent
        if app.suffix == ".app":
            return app
    return None


def _info_plist(app: Path) -> dict:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as fh:
            return plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}


def bundle_version(app: Path) -> Optional[str]:
    version = str(_info_plist(app).get("CFBundleShortVersionString") or "").strip()
    return version or None


def bundle_build(app: Optional[Path]) -> Optional[str]:
    """CFBundleVersion of the bundle, when it says more than the version."""
    if app is None:
        return None
    return str(_info_plist(app).get("CFBundleVersion") or "").strip() or None


def _running() -> dict:
    app = bundle_path()
    return {
        "version": (bundle_version(app) if app else None) or DEV_VERSION,
        "build": bundle_build(app),
        "bundle": str(app) if app else None,
        "executable": str(Path(sys.executable).resolve()),
        "frozen": bool(getattr(sys, "frozen", False)),
    }


# Captured once, when this process starts its copy of the module, and never
# re-read. A self-update swaps the bundle's Contents while the old process may
# keep serving requests (a failed pending-marker write leaves it alive), so
# reading Info.plist again would report the new build from the old process and
# hide the very failed update this exists to expose (issue #274).
_RUNNING = _running()


def current_version() -> str:
    """The version this process started from. See `info`."""
    return _RUNNING["version"]


def info() -> dict:
    """Which build of the agent is running, and from where (issue #274)."""
    return dict(_RUNNING)


def parse(version: str) -> Optional[tuple]:
    """'1.4.12' or 'v1.4.12' → (1, 4, 12); anything else → None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(version or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse(candidate), parse(current)
    return bool(a and b and a > b)
