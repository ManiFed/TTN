"""The node agent updates itself safely, or not at all.

A volunteer's node must pick up fixes without them reinstalling, and a bad
build must never leave it dead: checksum, version, signing team and a start-up
check gate the swap, and a version that won't stay up is rolled back.
"""

from __future__ import annotations

import hashlib
import shutil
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


class _UpdaterBase(unittest.TestCase):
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



class UpdaterTest(_UpdaterBase):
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


class BundleSafetyTest(_UpdaterBase):
    """Issue #256: a failed update must never leave the app unlaunchable,
    and a missing app must be reported loudly, not only as an event."""

    def names(self):
        return [n for n, _k in self.events]

    def test_missing_app_is_reported_and_no_update_is_attempted(self):
        import shutil
        shutil.rmtree(self.app)
        downloads = []
        upd = self.updater(current="1.2.0")
        upd._download = lambda url, dest: downloads.append(url)
        self.assertEqual(self.run_check(upd), "app_missing")
        self.assertEqual(downloads, [])
        self.assertIn("app_bundle_broken", self.names())
        broken = dict(self.events)["app_bundle_broken"]
        self.assertEqual(broken["severity"], "critical")
        self.assertIn("missing", upd.status()["problem"])

    def test_missing_executable_is_reported_once(self):
        (self.app / "Contents" / "MacOS" / "TelescopeNetNode").unlink()
        upd = self.updater()
        self.run_check(upd)
        self.run_check(upd)
        self.assertEqual(self.names().count("app_bundle_broken"), 1)
        self.assertIn("no executable", upd.problem)

    def test_unwritable_app_fails_before_touching_anything(self):
        with patch.object(self_update.os, "access", return_value=False):
            self.assertEqual(self.run_check(self.updater()), "failed")
        self.assertEqual(self.installed(), "1.2.0")
        self.assertFalse((self.app / ".update-staging").exists())
        self.assertEqual(self.events[-1][1]["detail"]["stage"], "preflight")

    def test_failed_swap_keeps_the_installed_app(self):
        real = Path.rename

        def rename(path, target):
            if ".update-staging" in str(path):
                raise OSError("disk full")
            return real(path, target)

        with patch.object(Path, "rename", rename):
            self.assertEqual(self.run_check(self.updater()), "failed")
        self.assertEqual(self.installed(), "1.2.0")
        self.assertTrue((self.app / "Contents" / "MacOS" / "TelescopeNetNode").is_file())
        self.assertNotIn("app_bundle_broken", self.names())

    def test_update_that_breaks_the_app_is_reported(self):
        upd = self.updater()
        real_download = upd._download

        def download(url, dest):
            real_download(url, dest)
            (self.app / "Contents" / "MacOS" / "TelescopeNetNode").unlink()

        upd._download = download
        with patch.object(upd, "_verify", side_effect=ValueError("bad build")):
            self.assertEqual(self.run_check(upd), "failed")
        self.assertIn("app_bundle_broken", self.names())

    def test_failed_rollback_restore_keeps_contents(self):
        self.run_check(self.updater())
        crashing = self.updater(current="1.3.0")
        real = Path.rename

        def rename(path, target):
            if path.name == "Contents.previous":
                raise OSError("busy")
            return real(path, target)

        with patch.object(Path, "rename", rename), \
                patch.object(self_update.telemetry, "event"):
            with self.assertRaises(OSError):
                crashing.rollback({"from": "1.2.0", "to": "1.3.0"}, reason="test")
        self.assertTrue((self.app / "Contents").is_dir())
        self.assertEqual(self.installed(), "1.3.0")

    def test_health_check_waits_out_an_in_progress_swap(self):
        """A health check racing the two renames in _swap() must not see the
        window where Contents is absent (false app_bundle_broken)."""
        import threading
        upd = self.updater()
        real = Path.rename
        in_window = threading.Event()
        release = threading.Event()

        def rename(path, target):
            result = real(path, target)
            if path.name == "Contents" and Path(target).name == "Contents.previous":
                in_window.set()          # Contents is gone right now
                release.wait(5)
            return result

        results = []
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))), \
                patch.object(Path, "rename", rename):
            swapper = threading.Thread(target=lambda: upd._swap(self.app / ".new"))
            (self.app / ".new" / "Contents").mkdir(parents=True)
            swapper.start()
            self.assertTrue(in_window.wait(5))
            self.assertFalse((self.app / "Contents").exists())
            checkers = [threading.Thread(target=lambda: results.append(upd.check_bundle()))
                        for _ in range(4)]
            for c in checkers:
                c.start()
            for c in checkers:
                c.join(0.3)
            # Every checker is blocked on the swap, none has answered yet.
            self.assertEqual(results, [])
            release.set()
            swapper.join(5)
            for c in checkers:
                c.join(5)
        # The swapped-in bundle here has no executable, so a real problem is
        # reported exactly once, but only after the swap finished.
        self.assertEqual(len(results), 4)
        self.assertEqual(self.names().count("app_bundle_broken"), 1)
        self.assertIn("no executable", upd.problem)

    def test_concurrent_health_checks_during_repeated_swaps_stay_quiet(self):
        import threading
        upd = self.updater()
        stop = threading.Event()
        seen = []

        def hammer():
            while not stop.is_set():
                seen.append(upd.check_bundle())

        staged = self.app / ".new"
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))):
            threads = [threading.Thread(target=hammer) for _ in range(4)]
            for th in threads:
                th.start()
            try:
                for _ in range(100):
                    exe = staged / "Contents" / "MacOS" / "TelescopeNetNode"
                    exe.parent.mkdir(parents=True)
                    exe.write_text("x")
                    upd._swap(staged)
                    shutil.rmtree(staged, ignore_errors=True)
            finally:
                stop.set()
                for th in threads:
                    th.join(5)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {None})
        self.assertNotIn("app_bundle_broken", self.names())

    def test_rollback_is_also_atomic_for_health_checks(self):
        import threading
        self.run_check(self.updater())
        upd = self.updater(current="1.3.0")
        real = Path.rename
        in_window, release, results = threading.Event(), threading.Event(), []

        def rename(path, target):
            result = real(path, target)
            if path.name == "Contents" and Path(target).name == "Contents.failed":
                in_window.set()
                release.wait(5)
            return result

        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))), \
                patch.object(Path, "rename", rename):
            rb = threading.Thread(target=lambda: upd.rollback(
                {"from": "1.2.0", "to": "1.3.0"}, reason="test"))
            rb.start()
            self.assertTrue(in_window.wait(5))
            chk = threading.Thread(target=lambda: results.append(upd.check_bundle()))
            chk.start()
            chk.join(0.3)
            self.assertEqual(results, [])
            release.set()
            rb.join(5)
            chk.join(5)
        self.assertEqual(results, [None])
        self.assertNotIn("app_bundle_broken", self.names())


class StagingAndLockTest(_UpdaterBase):
    """#256: staging is per-attempt, and one process updates at a time."""

    def test_each_attempt_stages_in_its_own_folder_and_cleans_up(self):
        seen = []
        upd = self.updater()
        real_download = upd._download

        def download(url, dest):
            seen.append(dest.parent)
            real_download(url, dest)

        upd._download = download
        self.assertEqual(self.run_check(upd), "installed")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].name.startswith(self_update.STAGING_PREFIX))
        self.assertEqual(seen[0].parent, self.app)
        self.assertEqual(list(self.app.glob(".update-staging*")), [])

    def test_leftover_staging_from_a_crash_is_removed(self):
        (self.app / (self_update.STAGING_PREFIX + "old") / "junk").mkdir(parents=True)
        (self.app / ".update-staging").mkdir()
        self.assertEqual(self.run_check(self.updater()), "installed")
        self.assertEqual(list(self.app.glob(".update-staging*")), [])

    def test_another_process_updating_means_busy_not_broken(self):
        upd = self.updater()
        other = self.updater()
        with other._exclusive():
            self.assertEqual(self.run_check(upd), "busy")
        self.assertEqual(self.installed(), "1.2.0")
        self.assertNotIn("update_failed", [n for n, _ in self.events])

    def test_app_removed_mid_check_fails_before_changing_anything(self):
        upd = self.updater()
        real = upd._preflight

        def preflight():
            real()
            shutil.rmtree(self.app)      # something else deletes the app

        upd._preflight = preflight
        self.assertEqual(self.run_check(upd), "failed")
        self.assertIn("app_bundle_broken", [n for n, _ in self.events])


class RepairTest(_UpdaterBase):
    """#256: a missing user-level app is put back at the same path."""

    def test_missing_app_is_restored_from_the_release(self):
        shutil.rmtree(self.app)
        upd = self.updater(current="1.2.0")
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))):
            self.assertIsNotNone(upd.check_bundle())
            self.assertEqual(upd.repair(), "repaired")
        self.assertEqual(self.installed(), "1.3.0")
        self.assertTrue((self.app / "Contents" / "MacOS" / "TelescopeNetNode").is_file())
        self.assertIsNone(upd.bundle_problem())
        self.assertIn("app_repaired", [n for n, _ in self.events])
        self.assertEqual(list(self.app.parent.glob(".*repair-*")), [])
        self.assertEqual(self.restarts, 0, "repair never restarts the node")
        # A newer restored build must not park every later update check.
        self.assertEqual(upd._read(self_update.PENDING_FILE), {})
        self.assertNotEqual(upd.check_and_install(), "verifying")

    def test_app_without_executable_is_replaced(self):
        (self.app / "Contents" / "MacOS" / "TelescopeNetNode").unlink()
        upd = self.updater()
        with patch.object(self_update.telemetry, "event"):
            self.assertEqual(upd.repair(), "repaired")
        self.assertTrue((self.app / "Contents" / "MacOS" / "TelescopeNetNode").is_file())
        self.assertFalse((self.app.parent / ".TelescopeNetNode.app.broken").exists())

    def test_healthy_app_is_left_alone(self):
        self.assertEqual(self.updater().repair(), "ok")

    def test_folder_that_needs_admin_is_not_touched(self):
        shutil.rmtree(self.app)
        upd = self.updater(current="1.2.0")
        with patch.object(self_update.os, "access", return_value=False):
            self.assertEqual(upd.repair(), "cannot_repair")
        self.assertFalse(self.app.exists())

    def test_bad_checksum_leaves_nothing_behind(self):
        shutil.rmtree(self.app)
        upd = self.updater(sha="0" * 64, current="1.2.0")
        with patch.object(self_update.telemetry, "event",
                          side_effect=lambda n, **k: self.events.append((n, k))):
            self.assertEqual(upd.repair(), "failed")
        self.assertFalse(self.app.exists())
        self.assertEqual(list(self.app.parent.iterdir()), [])
        self.assertIn("app_repair_failed", [n for n, _ in self.events])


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
