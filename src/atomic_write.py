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
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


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
