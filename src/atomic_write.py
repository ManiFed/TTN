"""Replace a file so that a crash or power cut leaves the old or the new one.

``open(path, "w")`` empties the file before writing it. On a telescope computer
that loses power mid-write, that leaves a truncated config.yaml or node state.
"""

from __future__ import annotations

import os
import stat
import tempfile
import time
from pathlib import Path


def atomic_write_text(path: str | os.PathLike, text: str) -> None:
    """Write *text* to *path* via a synced temp file and ``os.replace``.

    Keeps the existing file's permissions and writes through symlinks. A new
    file is readable by its owner only. Raises ``OSError`` on failure, with
    the original file untouched.
    """
    target = Path(os.path.realpath(path))
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    # A unique name, so two threads saving at once cannot share a temp file.
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                               dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        _replace(tmp, target)
        _sync_directory(target.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _sync_directory(directory: Path) -> None:
    """Make the rename itself durable. Windows cannot open a directory."""
    if os.name == "nt":
        return
    # Best effort: the new file is already in place, and some filesystems
    # reject fsync on a directory.
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _replace(source: str, target: Path) -> None:
    # Windows refuses the swap while another thread has the target open.
    for attempt in range(5):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))
