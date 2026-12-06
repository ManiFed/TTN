"""ChatGPT desktop's config belongs to the member: only our entry may change."""

import tempfile
import tomllib
import unittest
from pathlib import Path

from telescope_mcp import codex_config as codex

ARGS = ["--mcp", "--data-dir", "/Users/some one/Library/Application Support/x"]
OTHER = '''# my settings
model = "m"
note = """
[mcp_servers.telescope-net]
"""

[mcp_servers.railway]
command = "railway"
'''


class CodexConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ".codex" / "config.toml"

    def put(self, text):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(text)

    def entry(self):
        return tomllib.loads(self.path.read_text())["mcp_servers"]["telescope-net"]

    def add(self, command="agent"):
        return codex.register(command, ARGS, self.path)

    def test_fresh_file(self):
        self.assertTrue(self.add()[0])
        self.assertEqual(self.entry(), {"command": "agent", "args": ARGS})

    def test_add_then_remove_keeps_everything_else(self):
        original = OTHER.replace('note = """\n[mcp_servers.telescope-net]\n"""\n', "")
        self.put(original)
        self.assertTrue(self.add()[0])
        self.assertTrue(self.path.read_text().startswith(original))
        self.assertTrue(codex.remove(self.path)[0])
        self.assertEqual(self.path.read_text().rstrip(), original.rstrip())
        self.assertTrue(self.path.with_name("config.toml.backup").exists())

    def test_second_run_changes_nothing(self):
        self.add()
        first = self.path.read_text()
        self.assertIn("Already registered", self.add()[1])
        self.assertEqual(self.path.read_text(), first)

    def test_upgrade_keeps_member_settings(self):
        self.put('[mcp_servers.telescope-net]\ncommand = "old"\nargs = []\n'
                 'enabled = false\n\n[mcp_servers.telescope-net.env]\nA = "1"\n'
                 '\n# next\n[other]\nb = 2\n')
        self.assertTrue(self.add("new")[0])
        self.assertEqual(self.entry(), {"command": "new", "args": ARGS,
                                        "enabled": False, "env": {"A": "1"}})
        self.assertTrue(codex.remove(self.path)[0])
        self.assertEqual(self.path.read_text(), "\n# next\n[other]\nb = 2\n")

    def test_unsafe_files_are_left_untouched(self):
        for text in (
            "[broken",
            'mcp_servers = { railway = { command = "r" } }\n',
            '[mcp_servers]\ntelescope-net = { command = "old" }\n',
            OTHER,  # a look-alike header inside a multi-line string
        ):
            with self.subTest(text=text):
                self.put(text)
                if text is OTHER:
                    # Adding is safe; removal may refuse, but never damages.
                    self.add()
                    codex.remove(self.path)
                    after = tomllib.loads(self.path.read_text())
                    self.assertEqual(codex._others(after), tomllib.loads(OTHER))
                else:
                    self.assertFalse(self.add()[0])
                    self.assertEqual(self.path.read_text(), text)

    def test_multiline_values_in_our_entry_are_not_rewritten(self):
        for value in ('env = { SCRIPT = """\ncommand = x\nargs = y\n""" }\n',
                      'note = """\n  args = y\n"""\n'):
            with self.subTest(value=value):
                text = '[mcp_servers.telescope-net]\ncommand = "old"\nargs = []\n' + value
                self.put(text)
                self.assertFalse(self.add("new")[0])
                self.assertEqual(self.path.read_text(), text)

    def test_permissions_are_kept(self):
        self.put("a = 1\n")
        self.path.chmod(0o600)
        self.add()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_remove_without_a_file(self):
        self.assertTrue(codex.remove(self.path)[0])
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
