"""Which ASTAP star databases are installed, and what fields they cover."""
from __future__ import annotations

import platform
import re
from pathlib import Path
from typing import Optional

#: Where ASTAP's installers put the databases, in search order, per platform.
CATALOG_DIRS: dict[str, list[Path]] = {
    "Darwin": [Path("/usr/local/opt/astap"), Path("/opt/astap")],
    "Linux": [Path("/opt/astap"), Path("/usr/share/astap/data")],
}

#: Smallest image-height field (degrees) each family covers, as published
#: with ASTAP's database downloads. All of them reach up to about 6 degrees.
MIN_FOV_DEG = {"d80": 0.15, "d50": 0.2, "d20": 0.3, "d05": 0.6}

_DB_FILE = re.compile(r"^([a-z]\d\d)_\d{4}\.(?:1476|290|001)$", re.IGNORECASE)


def find_databases() -> tuple[Optional[Path], list[str]]:
    """(directory, families) for the first location holding database files."""
    for directory in CATALOG_DIRS.get(platform.system(), []):
        try:
            names = [p.name for p in directory.iterdir()]
        except OSError:
            continue
        families = sorted({m.group(1).lower() for m in map(_DB_FILE.match, names) if m})
        if families:
            return directory, families
    return None, []


#: Any file naming a published star database. Looser than _DB_FILE: only
#: the family prefix has to match, so a newer suffix is still recognised.
_DB_ANY = re.compile(r"^(?:d05|d20|d50|d80|g05|w08)_", re.IGNORECASE)


def has_databases() -> bool:
    """True when a star-database file is actually present.

    A non-empty folder is not evidence: ASTAP installs its own program files
    into the same folder as the databases, so "some file exists" reported a
    database as installed when none was (issue #207).
    """
    for directory in CATALOG_DIRS.get(platform.system(), []):
        try:
            names = [p.name for p in directory.iterdir()]
        except OSError:
            continue
        if any(_DB_ANY.match(name) for name in names):
            return True
    return False


def coverage_warning(families: list[str], fov_deg: Optional[float]) -> Optional[str]:
    """Why none of the installed databases suits this field, or None.

    Silent when the field or every family is unknown: no basis to complain.
    """
    known = [f for f in families if f in MIN_FOV_DEG]
    if not fov_deg or not known or any(fov_deg >= MIN_FOV_DEG[f] for f in known):
        return None
    smallest = min(MIN_FOV_DEG[f] for f in known)
    return (f"star database {'+'.join(f.upper() for f in known)} only covers fields of "
            f"{smallest} deg or more, this image is {fov_deg:.2f} deg: install D80")
