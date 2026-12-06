"""The running node agent's own version and app bundle location.

A packaged agent reads CFBundleShortVersionString from its own Info.plist,
which build_dmg.sh stamps with the release tag. A source checkout reports
"dev" and never self-updates.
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


def bundle_version(app: Path) -> Optional[str]:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as fh:
            info = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    version = str(info.get("CFBundleShortVersionString") or "").strip()
    return version or None


def current_version() -> str:
    app = bundle_path()
    return (bundle_version(app) if app else None) or DEV_VERSION


def parse(version: str) -> Optional[tuple]:
    """'1.4.12' or 'v1.4.12' → (1, 4, 12); anything else → None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(version or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse(candidate), parse(current)
    return bool(a and b and a > b)
