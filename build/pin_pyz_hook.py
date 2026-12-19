"""
PyInstaller runtime hook: keep reading modules from the build that started.

PyInstaller's importer reopens the executable by path for every lazily imported
module, at offsets read once at startup. When a self-update or reinstall puts a
new build at that path, a process that is still running (Claude keeps `--mcp`
ones alive for days) decompresses the wrong bytes and every tool fails with
``zlib.error: incorrect header check`` (issue #349); if the path is briefly
empty, the importer exits the process instead.

Holding the executable open from startup and reading from that handle keeps the
old file readable after it is renamed or deleted.

Everything stays inside the function: runtime hooks share the namespace of the
entry script.
"""


def _ttn_pin_pyz(archive):
    """Make ``archive.extract`` read through one handle opened now."""
    import marshal
    import os
    import zlib

    # Windows has no pread, and will not replace a running executable anyway.
    if not hasattr(os, "pread"):
        return False
    fd = os.open(archive._filename, os.O_RDONLY)
    start = archive._start_offset
    toc = archive.toc

    # Entry types from PyInstaller's PYZ format.
    code_types, namespace_package = (0, 1), 3

    def extract(name, raw=False):
        entry = toc.get(name)
        if entry is None:
            raise KeyError(f"No entry named {name!r} found in the archive!")
        typecode, offset, length = entry
        if typecode == namespace_package:
            return None
        # pread takes its own offset, so threads importing at once are safe.
        blob = os.pread(fd, length, start + offset)
        obj = zlib.decompress(blob)
        if typecode in code_types and not raw:
            obj = marshal.loads(obj)
        return obj

    archive.extract = extract
    return True


if getattr(__import__("sys"), "frozen", False):
    try:
        _ttn_pin_pyz(__import__("pyimod02_importers").pyz_archive)
    except Exception as exc:  # never stop the app from starting over this
        print(f"warning: could not pin the module archive: {exc}",
              file=__import__("sys").stderr)
