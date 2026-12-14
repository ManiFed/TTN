"""Which ASTAP star databases are installed, and what fields they cover."""
from __future__ import annotations

import platform
import re
from pathlib import Path
from typing import Optional

#: The member's own catalog folder on macOS. The node installs databases here,
#: so no administrator password is ever needed; ASTAP is always given the
#: folder explicitly (-d), so it does not have to be a system location.
USER_CATALOG_DIR = (Path.home() / "Library" / "Application Support"
                    / "TelescopeNet" / "astap")

#: Where databases are looked for, in search order, per platform: the
#: member's own folder first, then where ASTAP's own installers put them.
CATALOG_DIRS: dict[str, list[Path]] = {
    "Darwin": [USER_CATALOG_DIR, Path("/usr/local/opt/astap"), Path("/opt/astap")],
    "Linux": [Path("/opt/astap"), Path("/usr/share/astap/data")],
}

#: Smallest image-height field (degrees) each family covers, as published
#: with ASTAP's database downloads. All of them reach up to about 6 degrees.
MIN_FOV_DEG = {"d80": 0.15, "d50": 0.2, "d20": 0.3, "d05": 0.6}

#: One star-database file: a family prefix, an underscore, a numbered base
#: name, and a suffix. The suffix is deliberately not pinned to the .1476,
#: .290 and .001 files ASTAP ships today, because a newer database may use
#: another one. A numbered base name is required, so an installer
#: (d50_star_database.pkg) or a backup folder (d05_backup) never matches and
#: never counts as an installed database (issue #207).
_DB_FILE_NAME = re.compile(r"^([a-z]\d\d)_\d+\.[a-z0-9]+$", re.IGNORECASE)


def _database_families(directory: Path) -> list[str]:
    """Families whose numbered database files sit in this directory."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    families = set()
    for entry in entries:
        match = _DB_FILE_NAME.match(entry.name)
        if match and entry.is_file():
            families.add(match.group(1).lower())
    return sorted(families)


def find_databases() -> tuple[Optional[Path], list[str]]:
    """(directory, families) for the first location holding database files."""
    for directory in CATALOG_DIRS.get(platform.system(), []):
        families = _database_families(directory)
        if families:
            return directory, families
    return None, []


def has_databases() -> bool:
    """True when a star-database file is actually present.

    A non-empty folder is not evidence: ASTAP installs its own program files
    into the same folder as the databases, so "some file exists" reported a
    database as installed when none was (issue #207). Uses the same filename
    check as find_databases(), so setup and status never disagree.
    """
    return bool(find_databases()[1])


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
