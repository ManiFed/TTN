#!/usr/bin/env python3
"""Register the node's MCP server with Claude Desktop, so setup has no step 3.

Lives in the package rather than in scripts/ because both installers need it and
neither can rely on a Python interpreter being present: Windows members have
none at all, and the macOS /usr/bin/python3 is deprecated. The packaged agent
exposes it as `TelescopeNetNode --register-mcp`, which is what postinstall.sh
and install.nsi actually call.

Asking a member to hand-edit a JSON config file is the step that loses people:
it is invisible in the installer, easy to get subtly wrong, and produces a
silent failure (the tools simply never appear) with nothing to search for.

The delicate part is that claude_desktop_config.json is not ours. It may
already list other MCP servers the member depends on, so this merges one key
and leaves everything else exactly as it found it. If the file is present but
unparseable, it refuses rather than overwriting -- a corrupt config is the
member's to fix, and replacing it would silently delete their other tools.

    TelescopeNetNode --register-mcp
    TelescopeNetNode --deregister-mcp
    python3 -m telescope_mcp.register_client --command /path/to/agent   # dev
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import shutil
import sys
from pathlib import Path

from . import codex_config

logger = logging.getLogger("telescope_mcp.register_client")

#: The key we own inside "mcpServers". Everything else is left untouched.
SERVER_KEY = "telescope-net"


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")


def _home(*parts: str) -> Path:
    return Path.home().joinpath(*parts)


#: Claude Desktop, and ChatGPT desktop on macOS.
#:
#: Cursor, Windsurf and Claude Code all launch local MCP servers too and work
#: if configured by hand, but every extra path is another one to describe, test
#: and support. ChatGPT desktop on a Mac is the exception; its config is TOML
#: and shared with Codex, so it lives in codex_config.py rather than in the
#: JSON map below. ChatGPT on the web or a phone cannot reach a telescope on a
#: home network. See REMOTE_ONLY_NOTE.
#: A client is registered whether or not it is installed -- someone who adds
#: one later should find the telescope already there -- so this is a map of
#: where to write, not a list of what is present.
#:
#: They all read the same {"mcpServers": {...}} shape, which is why one entry
#: serves all of them. The only real differences are the path and, for the
#: editors, that the file is shared with a great deal of unrelated settings --
#: which is exactly why register() merges rather than writes.
CLIENTS: dict[str, dict[str, Path]] = {
    "Claude Desktop": {
        "Darwin": _home("Library/Application Support/Claude/claude_desktop_config.json"),
        "Windows": _appdata() / "Claude/claude_desktop_config.json",
        "Linux": _home(".config/Claude/claude_desktop_config.json"),
    },
}

#: How to tell whether a client is actually installed, so the installer can say
#: something true rather than announcing a tool nobody has.
_PRESENCE: dict[str, dict[str, Path]] = {
    "Claude Desktop": {
        "Darwin": Path("/Applications/Claude.app"),
        "Windows": Path(os.environ.get("LOCALAPPDATA") or "") / "AnthropicClaude",
        "Linux": _home(".local/share/applications/claude.desktop"),
    },
}


#: Claude Code keeps MCP servers in one big file of its own. We never add an
#: entry there (that is the member's choice), but an entry they made by hand
#: that points at a packaged agent which has since moved -- /Applications to
#: ~/Applications, or a renamed copy -- is repointed at the running one, or
#: "Failed to connect ... ENOENT" is all they get (issue #256).
CLAUDE_CODE_CONFIG = "~/.claude.json"
#: Only commands that are a packaged agent are ever repointed; a source
#: checkout's interpreter command is left exactly as the member wrote it.
_PACKAGED_SUFFIX = "/Contents/MacOS/TelescopeNetNode"


#: What to tell someone whose assistant cannot do this.
REMOTE_ONLY_NOTE = (
    "ChatGPT on the web or a phone connects only to remote servers on the "
    "internet, so it cannot see a telescope on your home network. Use Claude "
    "Desktop (https://claude.ai/download) or the ChatGPT desktop app on a Mac."
)


def config_path(client: str = "Claude Desktop") -> Path:
    """Where `client` keeps its MCP configuration on this platform."""
    system = platform.system()
    paths = CLIENTS.get(client) or CLIENTS["Claude Desktop"]
    return paths.get(system) or paths["Linux"]


def installed_clients() -> list[str]:
    """Which supported assistants are actually on this machine."""
    system = platform.system()
    found = []
    for name, paths in _PRESENCE.items():
        probe = paths.get(system) or paths.get("Linux")
        try:
            if probe and str(probe) != "" and probe.exists():
                found.append(name)
        except OSError:
            continue
    return found


def client_installed() -> bool:
    """Whether any supported assistant is installed."""
    return bool(installed_clients())


def register_all(command: str, data_dir: str,
                 prefix_args: list[str] | None = None) -> tuple[bool, str]:
    """Register with every supported assistant.

    Writes to all of them rather than only the ones present: an entry costs
    nothing, and someone who installs an assistant next week should find their
    telescope already there rather than having to re-run an installer they have
    long since thrown away.

    Succeeds if any client took it. One unwritable config -- a locked-down
    editor install, an unparseable file we must not touch -- is reported but
    does not fail the whole thing.
    """
    done, failed = [], []
    for name in CLIENTS:
        ok, message = register(command, data_dir, config_path(name), prefix_args)
        (done if ok else failed).append(f"{name}: {message}")

    # Only where it is installed: unlike Claude's, we do not create this file
    # for an app the member does not have. Its failure never fails Claude's.
    extra = ""
    if codex_config.present():
        ok, message = codex_config.register(
            command, entry(command, data_dir, prefix_args)["args"])
        extra = f"ChatGPT desktop: {message}"
        if ok:
            done.append(extra)

    code_ok, code_message = repoint_claude_code(command)
    if code_message:
        (done if code_ok else failed).append(f"Claude Code: {code_message}")

    present = installed_clients()
    lines = [f"Registered with {len(done)} assistant config(s)."]
    if present:
        lines.append("Installed here: " + ", ".join(present) + ".")
    else:
        lines.append("No assistant found yet; whichever you install will "
                     "already have the telescope.")
    if failed:
        lines.append("Could not write: " + "; ".join(failed))
    if extra:
        lines.append(extra)
    return bool(done), "\n".join(lines)


def _telescope_entries(data: dict) -> list[dict]:
    """Every telescope-net server entry in a Claude Code config."""
    found = []
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get(SERVER_KEY), dict):
        found.append(servers[SERVER_KEY])
    projects = data.get("projects")
    if isinstance(projects, dict):
        for project in projects.values():
            servers = project.get("mcpServers") if isinstance(project, dict) else None
            if isinstance(servers, dict) and isinstance(servers.get(SERVER_KEY), dict):
                found.append(servers[SERVER_KEY])
    return found


def _is_packaged_agent(command: str) -> bool:
    """Whether a command is unmistakably a copy of our app, renamed or not."""
    parts = Path(command).parts
    return (command.endswith("/TelescopeNetNode")
            and len(parts) >= 4 and parts[-3:-1] == ("Contents", "MacOS")
            and parts[-4].startswith("TelescopeNetNode")
            and parts[-4].endswith(".app"))


def missing_agent_entries(paths: list[Path] | None = None) -> list[tuple[str, str, str]]:
    """(config file, server name, command) for entries whose app is gone.

    Old versioned copies (TelescopeNetNode-1.0.149.app) leave these behind,
    under names we did not write (issue #349). Read only: they are reported,
    and the member decides whether to delete them.
    """
    if paths is None:
        paths = [config_path(), Path(os.path.expanduser(CLAUDE_CODE_CONFIG))]
    found = []
    for path in paths:
        data, error = load(path)
        if error:
            continue
        holders = [data]
        projects = data.get("projects")
        if isinstance(projects, dict):
            holders += [p for p in projects.values() if isinstance(p, dict)]
        for holder in holders:
            servers = holder.get("mcpServers")
            if not isinstance(servers, dict):
                continue
            for name, server in servers.items():
                command = server.get("command") if isinstance(server, dict) else None
                if (isinstance(command, str) and _is_packaged_agent(command)
                        and not os.path.exists(command)):
                    item = (str(path), name, command)
                    if item not in found:
                        found.append(item)
    return found


def repoint_claude_code(command: str, path: Path | None = None) -> tuple[bool, str]:
    """Point existing Claude Code telescope entries at ``command``.

    Returns (ok, message); the message is empty when there was nothing to do.
    Never creates an entry, never touches a non-packaged command, and never
    rewrites a file it cannot parse.
    """
    if not str(command).endswith(_PACKAGED_SUFFIX):
        return True, ""
    path = path or Path(os.path.expanduser(CLAUDE_CODE_CONFIG))
    if not path.exists():
        return True, ""
    data, error = load(path)
    if error:
        return False, error
    stale = [e for e in _telescope_entries(data)
             if str(e.get("command", "")).endswith(_PACKAGED_SUFFIX)
             and e.get("command") != command]
    if not stale:
        return True, ""
    for e in stale:
        e["command"] = command
    try:
        write(path, data)
    except OSError as exc:
        return False, f"Could not write {path}: {exc}"
    return True, (f"Pointed {len(stale)} telescope-net entr"
                  f"{'y' if len(stale) == 1 else 'ies'} in {path} at {command}.")


def remove_all() -> tuple[bool, str]:
    """Deregister from every supported assistant."""
    results = [remove(config_path(name))[1] for name in CLIENTS]
    message = f"Removed from {len(results)} assistant config(s)."
    if platform.system() == "Darwin":
        message += "\nChatGPT desktop: " + codex_config.remove()[1]
    return True, message


def load(path: Path) -> tuple[dict, str | None]:
    """Existing config, or an error explaining why we must not touch it."""
    if not path.exists():
        return {}, None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {}, f"Could not read {path}: {exc}"
    if not text.strip():
        return {}, None
    try:
        data = json.loads(text)
    except ValueError as exc:
        return {}, (
            f"{path} is not valid JSON ({exc}). Refusing to touch it — it may "
            f"list other MCP servers, and rewriting it would delete them. Fix "
            f"the file by hand, then re-run this."
        )
    if not isinstance(data, dict):
        return {}, f"{path} does not contain a JSON object. Refusing to touch it."
    return data, None


def write(path: Path, data: dict) -> None:
    """Write atomically, keeping one backup of whatever was there before."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".backup"))
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    # Created 0600 from the start (never briefly readable under a 022 umask:
    # ~/.claude.json holds the member's sign-in), then given the original
    # file's own permissions before it replaces it.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        if path.exists():
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)          # atomic: never a half-written config


def entry(command: str, data_dir: str, prefix_args: list[str] | None = None) -> dict:
    """The config entry that launches this agent in MCP mode.

    `prefix_args` covers running from a source checkout, where `command` is a
    bare Python interpreter and needs `-m src.main_service` before the flags.
    In a packaged build `command` is the agent itself and there is no prefix.
    """
    args = list(prefix_args or []) + ["--mcp"]
    if data_dir:
        args += ["--data-dir", data_dir]
    return {"command": command, "args": args}


def register(command: str, data_dir: str, path: Path,
             prefix_args: list[str] | None = None) -> tuple[bool, str]:
    data, error = load(path)
    if error:
        return False, error

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        return False, (f"'mcpServers' in {path} is not an object. Refusing to "
                       f"touch it.")

    desired = entry(command, data_dir, prefix_args)
    if servers.get(SERVER_KEY) == desired:
        return True, f"Already registered in {path} — nothing to change."

    existing = sorted(k for k in servers if k != SERVER_KEY)
    servers[SERVER_KEY] = desired
    data["mcpServers"] = servers
    try:
        write(path, data)
    except OSError as exc:
        return False, f"Could not write {path}: {exc}"

    kept = (f" Left {len(existing)} other MCP server(s) untouched: "
            f"{', '.join(existing)}." if existing else "")
    waiting = ("" if client_installed() else
               " Claude Desktop is not installed yet; the telescope will be "
               "there when it is.")
    return True, f"Registered '{SERVER_KEY}' in {path}.{kept}{waiting}"


def remove(path: Path) -> tuple[bool, str]:
    data, error = load(path)
    if error:
        return False, error
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_KEY not in servers:
        return True, f"Not registered in {path} — nothing to remove."
    servers.pop(SERVER_KEY)
    data["mcpServers"] = servers
    try:
        write(path, data)
    except OSError as exc:
        return False, f"Could not write {path}: {exc}"
    return True, f"Removed '{SERVER_KEY}' from {path}."


#: A member who deliberately removes the telescope from Claude should stay
#: removed. Left next to the config so it survives reinstalls.
OPT_OUT_MARKER = ".telescope-net-no-register"


def opted_out(path: Path) -> bool:
    return (path.parent / OPT_OUT_MARKER).exists()


def ensure_registered(command: str, data_dir: str,
                      prefix_args: list[str] | None = None) -> bool:
    """Put the entry back if it has gone. Returns True if it had to.

    Registering once at install time is not enough. Claude Desktop keeps its
    own settings in the same file and rewrites it from memory -- so an entry
    written while Claude is running is dropped again the next time it saves,
    silently, and the member opens it to find no telescope and an assistant
    answering from general knowledge instead. That is exactly what happened on
    the first real install.

    The agent runs continuously anyway, so it can simply check. Only ever adds
    what is missing; never rewrites a config it cannot parse, and never argues
    with a member who has opted out.
    """
    try:
        code_ok, code_message = repoint_claude_code(command)
        if code_message:
            logger.info("Claude Code config: %s", code_message)
    except Exception as exc:  # never let Claude Code's file stop Desktop's
        logger.debug("Claude Code repoint failed: %s", exc)
    path = config_path()
    if opted_out(path):
        return False
    data, error = load(path)
    if error:
        logger.debug("Not re-registering: %s", error)
        return False
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and servers.get(SERVER_KEY) == entry(
            command, data_dir, prefix_args):
        return False
    ok, message = register(command, data_dir, path, prefix_args)
    if ok:
        logger.info("Re-registered with Claude Desktop: %s", message)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--command", default="",
                        help="executable to launch (the packaged node agent)")
    parser.add_argument("--data-dir", default="",
                        help="the agent's data directory, passed through as --data-dir")
    parser.add_argument("--config", default="", help="override the config path")
    parser.add_argument("--remove", action="store_true", help="deregister instead")
    args = parser.parse_args()

    path = Path(args.config) if args.config else config_path()

    if args.remove:
        ok, message = remove(path)
    else:
        command = args.command or sys.executable
        ok, message = register(command, args.data_dir, path)

    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
