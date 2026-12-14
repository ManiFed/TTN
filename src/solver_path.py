"""Locate a plate-solver executable the way both commissioning and the
photometry pipeline need it: one resolver, so a "solver found" report always
means the solver call can actually launch it."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Optional

SOLVER_DIRS = (
    str(Path.home() / "Applications/ASTAP.app/Contents/MacOS"),
    "/Applications/ASTAP.app/Contents/MacOS",
    "/usr/local/bin", "/opt/homebrew/bin", "/opt/astap", "/usr/local/opt/astap",
)


def resolve_solver(solver: str) -> Optional[str]:
    """Return a runnable path for ``solver``, or None if it cannot be found.

    Besides PATH, looks in the frozen bundle and the usual install locations: a
    Finder-launched app gets a minimal PATH, so ``which astap`` fails even when
    ASTAP is installed or shipped inside the app.
    """
    if not solver:
        return None
    explicit = Path(solver).expanduser()
    if explicit.is_file():
        return str(explicit)
    found = shutil.which(solver)
    if found:
        return found
    if Path(solver).name != solver:
        return None
    dirs = list(SOLVER_DIRS)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.insert(0, meipass)
    for d in dirs:
        candidate = Path(d) / solver
        if candidate.is_file():
            return str(candidate)
    return None
