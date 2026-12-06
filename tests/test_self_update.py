"""The node agent updates itself safely, or not at all.

A volunteer's node must pick up fixes without them reinstalling, and a bad
build must never leave it dead: checksum, version, signing team and a start-up
check gate the swap, and a version that won't stay up is rolled back.
"""

from __future__ import annotations

import hashlib
import plistlib
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from src import app_version, self_update


def make_bundle(root: Path, version: str, marker: str = "") -> Path:
    app = root / "TelescopeNetNode.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    with open(app / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleShortVersionString": version}, fh)
    (app / "Contents" / "MacOS" / "TelescopeNetNode").write_text(marker or version)
    return app


class FakeRun:
    """Stands in for ditto, codesign and the new binary's --version."""

    def __init__(self, team="", new_team=None, version_ok=True):
        self.team, self.new_team, self.version_ok = team, new_team, version_ok
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0].endswith("ditto"):
            with zipfile.ZipFile(cmd[3]) as zf:
                zf.extractall(cmd[4])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0].endswith("codesign") and cmd[1] == "-dv":
            team = self.team if "update-staging" not in cmd[2] else (
                self.new_team if self.new_team is not None else self.team)
            return subprocess.CompletedProcess(
                cmd, 0, "", f"TeamIdentifier={team or 'not set'}\n")
        if cmd[0].endswith("codesign"):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[-1] == "--version":
            exe = Path(cmd[0])
            out = exe.read_text() if self.version_ok else "boom"
            return subprocess.CompletedProcess(cmd, 0 if self.version_ok else 1, out, "")
        raise AssertionError(cmd)


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.app = make_bundle(root / "Applications", "1.2.0")
        self.data = root / "data"
        # The release zip, built the way release.yml builds it.
        build = root / "build"
        new = make_bundle(build, "1.3.0")
        self.zip = root / "TelescopeNetNode-macOS.app.zip"
        with zipfile.ZipFile(self.zip, "w") as zf:
            for p in new.rglob("*"):
                zf.write(p, p.relative_to(build))
        self.sha = hashlib.sha256(self.zip.read_bytes()).hexdigest()
        self.restarts = 0
        self.events = []

    def tearDown(self):
        self.tmp.cleanup()

    def updater(self, run=None, busy=False, sha=None, latest="1.3.0", current=None):
        def download(url, dest):
            dest.write_bytes(self.zip.read_bytes())

        def restart():
            self.restarts += 1

        return self_update.SelfUpdater(
            data_dir=self.data,
            fetch_versions=lambda: {
                "latest": latest,
                "node_macos_update_url": "https://example.test/x.zip",
                "node_macos_update_sha256": sha or self.sha},
            can_update_now=lambda: not busy,
            request_restart=restart,
            app=self.app, current=current, run=run or FakeRun(), download=download)

    def installed(self):
        return app_version.bundle_version(self.app)

    def run_check(self, upd):
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))):
            return upd.check_and_install()

    def test_installs_newer_release_and_restarts(self):
        self.assertEqual(self.run_check(self.updater()), "installed")
        self.assertEqual(self.installed(), "1.3.0")
        self.assertTrue((self.app / "Contents.previous").is_dir())
        self.assertFalse((self.app / ".update-staging").exists(), "staging cleaned up")
        self.assertEqual(self.restarts, 1)

    def test_never_updates_while_observing(self):
        self.assertEqual(self.run_check(self.updater(busy=True)), "busy")
        self.assertEqual(self.installed(), "1.2.0")

    def test_same_version_is_left_alone(self):
        self.assertEqual(self.run_check(self.updater(latest="1.2.0")), "current")

    def test_checksum_mismatch_is_refused(self):
        self.assertEqual(self.run_check(self.updater(sha="0" * 64)), "failed")
        self.assertEqual(self.installed(), "1.2.0")
        self.assertEqual(self.restarts, 0)
        self.assertEqual(self.events[-1][0], "update_failed")
        self.assertEqual(self.events[-1][1]["severity"], "error")

    def test_build_that_fails_to_start_is_refused(self):
        self.assertEqual(self.run_check(self.updater(run=FakeRun(version_ok=False))), "failed")
        self.assertEqual(self.installed(), "1.2.0")

    def test_signed_install_rejects_another_team(self):
        run = FakeRun(team="TEAM1", new_team="EVIL2")
        self.assertEqual(self.run_check(self.updater(run=run)), "failed")
        self.assertEqual(self.installed(), "1.2.0")

    def test_signed_install_accepts_same_team(self):
        run = FakeRun(team="TEAM1")
        self.assertEqual(self.run_check(self.updater(run=run)), "installed")
        self.assertTrue(any(c[:2] == ["/usr/bin/codesign", "--verify"] for c in run.calls))

    def test_source_checkout_never_updates(self):
        upd = self.updater(current="dev")
        self.assertEqual(self.run_check(upd), "dev")

    def test_healthy_new_version_is_finalised(self):
        self.run_check(self.updater())
        after = self.updater(current="1.3.0")
        with patch.object(self_update.telemetry, "event"):
            self.assertEqual(after.on_startup(), "verifying")
            self.assertTrue(after.mark_healthy())
        self.assertFalse((self.app / "Contents.previous").exists())

    def test_version_that_wont_stay_up_is_rolled_back_and_skipped(self):
        self.run_check(self.updater())
        crashing = self.updater(current="1.3.0")
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))):
            outcomes = [crashing.on_startup()
                        for _ in range(self_update.MAX_START_ATTEMPTS + 1)]
        self.assertEqual(outcomes[-1], "rolled_back")
        self.assertEqual(self.installed(), "1.2.0")
        self.assertEqual(self.events[-1][0], "update_rolled_back")
        # And it does not try that version again.
        back = self.updater(current="1.2.0")
        self.assertEqual(self.run_check(back), "skipped_bad_version")


class VersionTest(unittest.TestCase):
    def test_compare(self):
        self.assertTrue(app_version.is_newer("1.10.0", "1.9.9"))
        self.assertTrue(app_version.is_newer("v2.0.0", "1.99.99"))
        self.assertFalse(app_version.is_newer("1.2.0", "1.2.0"))
        self.assertFalse(app_version.is_newer("garbage", "1.0.0"))
        self.assertFalse(app_version.is_newer("1.3.0", "dev"))

    def test_bundle_path_from_executable(self):
        exe = "/Applications/TelescopeNetNode.app/Contents/MacOS/TelescopeNetNode"
        self.assertEqual(app_version.bundle_path(exe),
                         Path("/Applications/TelescopeNetNode.app").resolve())
        self.assertIsNone(app_version.bundle_path("/usr/bin/python3"))


if __name__ == "__main__":
    unittest.main()
