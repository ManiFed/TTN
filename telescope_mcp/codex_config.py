"""Add or remove the node's entry in ChatGPT desktop's config (macOS).

ChatGPT desktop shares ~/.codex/config.toml with Codex. The file holds the
member's own settings, so edits are made to our lines only, and the result is
parsed and compared with the original before anything is written: if anything
other than what we meant to change would differ, the file is left alone.
"""

from __future__ import annotations

import json
import os
import platform
import plistlib
import re
import shutil
import tempfile
from pathlib import Path

NAME = "telescope-net"
APP = Path("/Applications/ChatGPT.app")

#: A table header on its own line, e.g. [mcp_servers.x] or [[products]].
_HEADER = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
_OURS = re.compile(r"""^mcp_servers\s*\.\s*(["']?)%s\1(\s*\..*)?$""" % NAME)


def config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


def present() -> bool:
    """Whether this Mac has something that reads the file.

    The older ChatGPT app has the same file name but a different bundle id and
    does not read it.
    """
    if platform.system() != "Darwin":
        return False
    if config_path().parent.is_dir():
        return True
    try:
        with open(APP / "Contents/Info.plist", "rb") as handle:
            return plistlib.load(handle).get("CFBundleIdentifier") == "com.openai.codex"
    except (OSError, ValueError):
        return False


def _read(path: Path) -> tuple[str, dict]:
    import tomllib

    text = path.read_bytes().decode("utf-8") if path.exists() else ""
    return text, tomllib.loads(text)


def _others(data: dict) -> dict:
    """Everything in the config that is not ours."""
    rest = dict(data)
    servers = dict(rest.pop("mcp_servers", {}))
    servers.pop(NAME, None)
    if servers:
        rest["mcp_servers"] = servers
    return rest


def _save(path: Path, old: str, new: str, entry: dict | None = None) -> str | None:
    """Verify, back up and atomically replace. Returns why it refused."""
    import tomllib

    try:
        parsed = tomllib.loads(new)
        if _others(parsed) != _others(tomllib.loads(old)):
            return "the edit would have changed other settings"
        if entry is not None and parsed["mcp_servers"][NAME] != entry:
            return "the edit would have changed settings you added to our entry"
    except (ValueError, TypeError, KeyError):
        return "the entry is written in a form this cannot safely edit"
    target = path.resolve()  # keep a symlinked config a symlink
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.copy2(target, target.with_name(target.name + ".backup"))
    # mkstemp creates the file 0600; this config can hold tokens.
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    with os.fdopen(fd, "wb") as handle:
        handle.write(new.encode("utf-8"))
    if target.exists():
        shutil.copymode(target, tmp)
    os.replace(tmp, target)
    return None


def register(command: str, args: list[str], path: Path | None = None) -> tuple[bool, str]:
    path = path or config_path()
    try:
        text, data = _read(path)
        entry = data.get("mcp_servers", {}).get(NAME)
        if entry and entry.get("command") == command and entry.get("args") == args:
            return True, f"Already registered in {path} — nothing to change."

        # JSON strings and arrays of strings are valid TOML.
        ours = [f"command = {json.dumps(command, ensure_ascii=False)}\n",
                f"args = {json.dumps(args, ensure_ascii=False)}\n"]
        lines = text.splitlines(keepends=True)
        if entry is None:
            gap = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
            new = text + gap + f"[mcp_servers.{NAME}]\n" + "".join(ours)
        else:
            # Update command and args only, keeping anything the member added.
            start = next((i for i, line in enumerate(lines)
                          if (m := _HEADER.match(line))
                          and (o := _OURS.match(m.group(1))) and not o.group(2)), None)
            if start is None:
                return False, f"Left {path} alone: could not find our section to update."
            end = next((i for i in range(start + 1, len(lines))
                        if _HEADER.match(lines[i])), len(lines))
            kept = [line for line in lines[start + 1:end]
                    if not re.match(r"\s*(command|args)\s*=", line)]
            new = "".join(lines[:start + 1] + ours + kept + lines[end:])
        # The line edit does not understand multi-line values, so _save also
        # checks that only command and args differ within our entry.
        wanted = {**(entry or {}), "command": command, "args": args}
        refused = _save(path, text, new, wanted)
    except ImportError:
        return False, f"Left {path} alone: this Python cannot read TOML."
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return False, f"Left {path} alone: {exc}"
    if refused:
        return False, f"Left {path} alone: {refused}."
    return True, f"Registered '{NAME}' in {path}."


def remove(path: Path | None = None) -> tuple[bool, str]:
    path = path or config_path()
    try:
        if not path.exists():
            return True, f"Not registered in {path} — nothing to remove."
        text, data = _read(path)
        if NAME not in data.get("mcp_servers", {}):
            return True, f"Not registered in {path} — nothing to remove."
        kept, pending, skipping = [], [], False
        for line in text.splitlines(keepends=True):
            header = _HEADER.match(line)
            if header:
                skipping = bool(_OURS.match(header.group(1)))
                if not skipping:
                    kept += pending  # comments that introduce the next table
                pending = []
            if not skipping:
                kept.append(line)
            elif not line.strip() or line.lstrip().startswith("#"):
                pending.append(line)
            else:
                pending = []
        new = "".join(kept + pending)
        import tomllib
        if NAME in tomllib.loads(new).get("mcp_servers", {}):
            return False, f"Left {path} alone: could not remove our entry safely."
        refused = _save(path, text, new)
    except ImportError:
        return False, f"Left {path} alone: this Python cannot read TOML."
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return False, f"Left {path} alone: {exc}"
    if refused:
        return False, f"Left {path} alone: {refused}."
    return True, f"Removed '{NAME}' from {path}."
