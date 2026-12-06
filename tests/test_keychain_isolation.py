import subprocess
import sys
import tempfile
import unittest

import keyring

from tests.memory_keyring import MemoryKeyring


class KeychainIsolationTest(unittest.TestCase):
    def test_this_process_uses_the_fake(self):
        self.assertIsInstance(keyring.get_keyring(), MemoryKeyring)

    def test_subprocesses_use_the_fake(self):
        out = subprocess.run(
            [sys.executable, "-c",
             "import keyring; print(type(keyring.get_keyring()).__name__)"],
            cwd=tempfile.gettempdir(), capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "MemoryKeyring")
