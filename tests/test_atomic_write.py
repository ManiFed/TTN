"""A failed or interrupted save must not damage the file already on disk."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.atomic_write import atomic_write_text


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name)
        self.path = self.dir / "config.yaml"
        self.path.write_text("old: true\n", encoding="utf-8")

    def test_replaces_content_and_leaves_no_temp_file(self):
        atomic_write_text(self.path, "new: true\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new: true\n")
        self.assertEqual(os.listdir(self.dir), ["config.yaml"])

    def test_failure_before_the_swap_keeps_the_old_file(self):
        for step in ("os.fsync", "os.replace"):
            with self.subTest(step=step), \
                 patch(f"src.atomic_write.{step}", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    atomic_write_text(self.path, "new: true\n")
            self.assertEqual(self.path.read_text(encoding="utf-8"), "old: true\n")
            self.assertEqual(os.listdir(self.dir), ["config.yaml"])

    @unittest.skipIf(os.name == "nt", "no directory fsync on Windows")
    def test_syncs_the_directory_after_the_swap(self):
        events = []
        real_replace, real_fsync = os.replace, os.fsync

        def replace(a, b):
            events.append("replace")
            real_replace(a, b)

        def fsync(fd):
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            events.append("sync dir" if is_dir else "sync file")
            real_fsync(fd)

        with patch("src.atomic_write.os.replace", side_effect=replace), \
             patch("src.atomic_write.os.fsync", side_effect=fsync):
            atomic_write_text(self.path, "new: true\n")
        self.assertEqual(events, ["sync file", "replace", "sync dir"])

    def test_retries_a_briefly_locked_target(self):
        real = os.replace
        calls = []

        def locked_once(a, b):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError("in use")
            real(a, b)

        with patch("src.atomic_write.os.replace", side_effect=locked_once):
            atomic_write_text(self.path, "new: true\n")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new: true\n")

    @unittest.skipIf(os.name == "nt", "POSIX permissions and symlinks")
    def test_keeps_permissions_and_writes_through_symlinks(self):
        os.chmod(self.path, 0o640)
        link = self.dir / "link.yaml"
        link.symlink_to(self.path)
        atomic_write_text(link, "new: true\n")
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "new: true\n")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
