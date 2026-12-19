"""The MCP server, saying so plainly when the software itself cannot load.

The MCP library shows the model only "Error executing tool <name>" for a crash.
When the crash is the packaged app failing to read its own modules (issue #349),
that leaves the member with nothing to do; the fix is a restart, so say that.
"""

from __future__ import annotations

import traceback
import zlib

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

#: Frames that belong to Python's or PyInstaller's import machinery.
_IMPORT_FRAMES = ("pyimod", "pin_pyz_hook", "<frozen importlib")


def load_failure(exc: BaseException) -> BaseException | None:
    """The import failure behind ``exc``, or None if it is something else.

    A ``zlib.error`` counts only when raised while importing: a damaged image
    or download raises the same type and a restart would not help it.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ImportError):
            return exc
        if isinstance(exc, zlib.error) and any(
                marker in frame.filename
                for frame in traceback.extract_tb(exc.__traceback__)
                for marker in _IMPORT_FRAMES):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


class NodeMCPServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            cause = load_failure(exc)
            if cause is None:
                raise
            raise ToolError(
                f"Error executing tool {name}: the telescope software could "
                f"not load part of itself ({type(cause).__name__}: {cause}). "
                "This usually means it was updated or reinstalled while this "
                "assistant was open. Quit the assistant completely and open it "
                "again; if it still happens, reinstall from thetelescope.net."
            ) from exc
