#!/usr/bin/env python3
"""A running agent must survive its executable being replaced (issue #349).

Run with:  python3 -m pytest tests/test_frozen_import.py
"""

import asyncio
import json
import marshal
import os
import runpy
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace

from mcp.server.mcpserver.exceptions import ToolError

from telescope_mcp import register_client as reg
from telescope_mcp.node_server import NodeMCPServer

REPO = Path(__file__).resolve().parents[1]
pin = runpy.run_path(str(REPO / "build" / "pin_pyz_hook.py"))["_ttn_pin_pyz"]


@unittest.skipUnless(hasattr(os, "pread"), "no pread: the hook does nothing")
class PinnedArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exe = Path(tmp.name) / "TelescopeNetNode"
        blob = zlib.compress(marshal.dumps(compile("x = 1", "m", "exec")))
        self.exe.write_bytes(b"HEADER" + blob)
        self.archive = SimpleNamespace(
            _filename=str(self.exe), _start_offset=6,
            toc={"m": (0, 0, len(blob)), "ns": (3, 0, 0)})
        self.assertTrue(pin(self.archive))

    def load(self):
        scope = {}
        exec(self.archive.extract("m"), scope)
        return scope["x"]

    def test_replaced_by_another_build(self):
        new = self.exe.with_suffix(".new")
        new.write_bytes(b"a different build entirely" * 20)
        os.replace(new, self.exe)
        self.assertEqual(self.load(), 1)

    def test_removed(self):
        self.exe.unlink()
        self.assertEqual(self.load(), 1)

    def test_namespace_package_and_missing_entry(self):
        self.assertIsNone(self.archive.extract("ns"))
        with self.assertRaises(KeyError):
            self.archive.extract("nope")

    def test_the_build_runs_the_hook(self):
        spec = (REPO / "build" / "node_agent.spec").read_text()
        self.assertIn('"pin_pyz_hook.py"', spec)


class LoadFailureMessageTest(unittest.TestCase):
    def call(self, body) -> str:
        server = NodeMCPServer(name="t")
        server.tool(name="boom")(body)
        with self.assertRaises(ToolError) as caught:
            asyncio.run(server.call_tool("boom", {}))
        return str(caught.exception)

    def test_a_module_that_cannot_be_read_says_what_to_do(self):
        def body() -> str:
            # As the importer raises it: from a frame in the import machinery.
            code = compile("import zlib\nzlib.decompress(b'stale')",
                           "pyimod02_importers.py", "exec")
            exec(code, {})
            return ""
        message = self.call(body)
        self.assertIn("incorrect header check", message)
        self.assertIn("Quit the assistant", message)

    def test_an_import_error_says_what_to_do(self):
        def body() -> str:
            import not_a_module_349  # noqa: F401
            return ""
        self.assertIn("Quit the assistant", self.call(body))

    def test_bad_data_is_not_blamed_on_the_install(self):
        def body() -> str:
            zlib.decompress(b"a damaged download")
            return ""
        self.assertEqual(self.call(body), "Error executing tool boom")


class MissingAgentEntriesTest(unittest.TestCase):
    def test_reports_only_our_missing_copies_and_changes_nothing(self):
        gone = ("/nowhere/TelescopeNetNode-1.0.149.app/Contents/MacOS/"
                "TelescopeNetNode")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.json"
            text = json.dumps({
                "mcpServers": {
                    "old-telescope": {"command": gone},
                    "someone-elses": {"command": "/nowhere/other-server"},
                    "lookalike": {"command": "/nowhere/bin/TelescopeNetNode"},
                },
                "projects": {"/p": {"mcpServers": {"tn": {"command": gone}}}},
            })
            path.write_text(text)
            self.assertEqual(
                reg.missing_agent_entries([path]),
                [(str(path), "old-telescope", gone), (str(path), "tn", gone)])
            self.assertEqual(path.read_text(), text)


if __name__ == "__main__":
    unittest.main()
