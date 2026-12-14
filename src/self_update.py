"""
Self-update for the packaged macOS node agent.

Over a 30-night trial a volunteer's node will need fixes. If every fix meant
asking them to download and reinstall, "runs without help" would be false. So
the agent updates itself:

  1. A few times a day, only in daylight with nothing observing, it asks the
     cloud for the newest release (GET /api/v1/versions).
  2. It downloads the zipped app bundle over HTTPS, checks the SHA-256 the
     release published, unpacks it, and checks it: right version, same code
     signing team as the running app (when signed), and the new binary runs
     `--version` successfully.
  3. It swaps the bundle's Contents directory in place and exits; launchd's
     KeepAlive starts the new version. The installer puts the app in the
     member's own ~/Applications (or, for older installs, makes the
     /Applications bundle theirs), so no password is ever needed. The new
     build is unpacked into a fresh, uniquely named staging folder inside the
     bundle, so the final swap is a same-directory rename, and only one node
     process at a time may update (a lock file in the data directory).
  4. If the new version keeps failing to start, the next start rolls back to
     the previous Contents and never retries that version.
  5. If the installed app has gone missing (issue #256) and its folder is the
     member's to write, the agent puts a verified copy of the newest release
     back at the same path, so the Claude MCP, which starts the node from that
     path, works again without anyone reinstalling.

Every outcome is a telemetry event; failures are error severity, so they
reach the cloud as incidents.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

from src import app_version, telemetry

logger = logging.getLogger("self_update")

CHECK_INTERVAL_S = 6 * 3600
#: How often the installed app is checked for being launchable (#256).
BUNDLE_CHECK_INTERVAL_S = 10 * 60
FIRST_CHECK_DELAY_S = 15 * 60
#: Uptime after which a freshly installed version counts as healthy.
HEALTHY_AFTER_S = 10 * 60
#: Starts allowed for a new version before it is rolled back.
MAX_START_ATTEMPTS = 3
MAX_DOWNLOAD_BYTES = 600 * 1024 * 1024

PENDING_FILE = "update_pending.json"
SKIP_FILE = "update_skip.json"
LOCK_FILE = "update.lock"
#: Prefix of the per-attempt staging folder inside the bundle.
STAGING_PREFIX = ".update-staging-"


class BundleUnavailable(RuntimeError):
    """The installed app cannot be updated in place; nothing was changed."""


class UpdateLocked(RuntimeError):
    """Another node process is updating this install right now."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path) -> None:
    import requests
    if not url.startswith("https://"):
        raise ValueError("update URL must be https")
    with requests.get(url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        total = 0
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(1024 * 1024):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ValueError("update download too large")
                fh.write(chunk)


class SelfUpdater:
    def __init__(
        self,
        data_dir: Path,
        fetch_versions: Callable[[], dict],
        can_update_now: Callable[[], bool],
        request_restart: Callable[[], None],
        enabled: Callable[[], bool] = lambda: True,
        app: Optional[Path] = None,
        current: Optional[str] = None,
        run: Callable = subprocess.run,
        download: Callable[[str, Path], None] = _download,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._fetch_versions = fetch_versions
        self._can_update_now = can_update_now
        self._request_restart = request_restart
        self._enabled = enabled
        self.app = app if app is not None else app_version.bundle_path()
        self.current = current or (
            app_version.bundle_version(self.app) if self.app else None
        ) or app_version.DEV_VERSION
        self._run = run
        self._download = download
        self._stop = threading.Event()
        self._started_mono = time.monotonic()
        #: Why the installed app is not launchable, once noticed (#256).
        self.problem: Optional[str] = None
        #: Held while Contents is being renamed (install swap, rollback) so a
        #: concurrent health check never sees the window between the two
        #: renames and reports a false app_bundle_broken (#256).
        self._bundle_lock = threading.RLock()

    # ── markers ────────────────────────────────────────────────────────────

    def _read(self, name: str) -> dict:
        try:
            return json.loads((self.data_dir / name).read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, name: str, data: dict) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / name).write_text(json.dumps(data))

    def _clear(self, name: str) -> None:
        try:
            (self.data_dir / name).unlink()
        except FileNotFoundError:
            pass

    @contextmanager
    def _exclusive_or_wait(self, timeout_s: float = 30.0):
        """Like _exclusive, but wait a little for another process to finish."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                with self._exclusive():
                    yield
                return
            except UpdateLocked:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)

    @contextmanager
    def _exclusive(self):
        """Hold the install lock, or raise UpdateLocked.

        The LaunchAgent service and a second copy of the agent (a Finder
        launch, an MCP start) can each run this updater. Two of them working
        on one bundle is how one process's cleanup can delete the other's
        staging folder mid-update (#256), so only one may touch it at a time.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fh = open(self.data_dir / LOCK_FILE, "a+")
        try:
            try:
                import fcntl
            except ImportError:  # not macOS/Linux: no other process to race
                yield
                return
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise UpdateLocked("another node process is updating") from exc
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    # ── startup / health ───────────────────────────────────────────────────

    def on_startup(self) -> str:
        """Count starts of a just-installed version; roll back a bad one."""
        pending = self._read(PENDING_FILE)
        if not pending:
            return "none"
        if pending.get("to") != self.current:
            # The swap never took effect; nothing to verify.
            self._clear(PENDING_FILE)
            telemetry.event("update_failed", severity="error",
                            detail={"to": pending.get("to"),
                                    "running": self.current,
                                    "stage": "swap_not_effective"})
            return "not_applied"
        pending["attempts"] = int(pending.get("attempts") or 0) + 1
        if pending["attempts"] > MAX_START_ATTEMPTS:
            self.rollback(pending, reason="did not stay up")
            return "rolled_back"
        self._write(PENDING_FILE, pending)
        return "verifying"

    def mark_healthy(self) -> bool:
        """After the new version has run a while, make the update final."""
        pending = self._read(PENDING_FILE)
        if not pending or pending.get("to") != self.current:
            return False
        self._clear(PENDING_FILE)
        if self.app:
            shutil.rmtree(self.app / "Contents.previous", ignore_errors=True)
        telemetry.event("update_installed", severity="info",
                        detail={"from": pending.get("from"), "to": self.current})
        return True

    def rollback(self, pending: dict, reason: str) -> None:
        previous = self.app / "Contents.previous" if self.app else None
        if previous is None or not previous.is_dir():
            self._clear(PENDING_FILE)
            telemetry.event("update_failed", severity="error",
                            detail={"to": pending.get("to"),
                                    "stage": "rollback_unavailable",
                                    "reason": reason})
            return
        failed = self.app / "Contents.failed"
        with self._bundle_lock, self._exclusive_or_wait():
            shutil.rmtree(failed, ignore_errors=True)
            (self.app / "Contents").rename(failed)
            try:
                previous.rename(self.app / "Contents")
            except OSError:
                # Never leave the bundle without Contents (#256).
                failed.rename(self.app / "Contents")
                raise
        shutil.rmtree(failed, ignore_errors=True)
        self._clear(PENDING_FILE)
        self._write(SKIP_FILE, {"version": pending.get("to")})
        telemetry.event("update_rolled_back", severity="error",
                        detail={"bad_version": pending.get("to"),
                                "restored": pending.get("from"),
                                "reason": reason})
        self._request_restart()

    # ── checking and installing ────────────────────────────────────────────

    # ── installed bundle health (#256) ─────────────────────────────────────

    def bundle_problem(self) -> Optional[str]:
        """Why the installed app could not be launched again, or None.

        The Claude MCP configs start the node from this bundle's executable,
        so a bundle without one leaves the member with no telescope control
        after the next restart, even though this process keeps running.
        """
        if self.app is None:
            return None
        # Wait out an in-progress Contents swap instead of observing the
        # transient window between its two renames.
        with self._bundle_lock:
            if not self.app.is_dir():
                return f"the installed app is missing: {self.app} does not exist"
            exe = self.app / "Contents" / "MacOS" / self.app.stem
            if not exe.is_file():
                return (f"the installed app at {self.app} has no executable "
                        f"(Contents/MacOS/{self.app.stem})")
            return None

    def check_bundle(self) -> Optional[str]:
        """Report, once per problem, when the installed app is not launchable."""
        problem = self.bundle_problem()
        if problem and problem != self.problem:
            logger.error("Installed app is broken: %s", problem)
            telemetry.event("app_bundle_broken", severity="critical",
                            detail={"app": str(self.app), "running": self.current,
                                    "problem": problem,
                                    "fix": "reinstall TelescopeNetNode; the Claude "
                                           "MCP starts the node from this path"})
        self.problem = problem
        return problem

    def status(self) -> dict:
        return {"running": self.current,
                "app": str(self.app) if self.app else None,
                "problem": self.problem}

    def _preflight(self) -> None:
        """Refuse to start an update that cannot finish; change nothing."""
        problem = self.bundle_problem()
        if problem:
            raise BundleUnavailable(problem)
        if not os.access(self.app, os.W_OK):
            raise BundleUnavailable(
                f"cannot write to {self.app} (installed by an administrator?); "
                "install the update with the installer instead")

    def check_and_install(self) -> str:
        if self.app is None or app_version.parse(self.current) is None:
            return "dev"
        if self.check_bundle():
            return "app_missing"
        if not self._enabled():
            return "disabled"
        if self._read(PENDING_FILE):
            return "verifying"
        if not self._can_update_now():
            return "busy"
        self._clean_stale_staging()
        info = self._fetch_versions() or {}
        latest = str(info.get("latest") or "")
        if not app_version.is_newer(latest, self.current):
            return "current"
        if self._read(SKIP_FILE).get("version") == latest:
            return "skipped_bad_version"
        url = str(info.get("node_macos_update_url") or "")
        expected = str(info.get("node_macos_update_sha256") or "").lower()
        if not url or len(expected) != 64:
            return "no_asset"
        try:
            with self._exclusive():
                self._install(url, expected, latest)
        except UpdateLocked:
            return "busy"
        except Exception as exc:
            logger.warning("Self-update to %s failed: %s", latest, exc)
            stage = "preflight" if isinstance(exc, BundleUnavailable) else "install"
            telemetry.event("update_failed", severity="error",
                            detail={"to": latest, "from": self.current,
                                    "stage": stage, "error": str(exc)[:300]})
            # A failed update must never pass quietly if it left the app
            # unlaunchable (#256).
            self.check_bundle()
            return "failed"
        return "installed"

    def _clean_stale_staging(self) -> None:
        """Remove staging folders a crashed earlier attempt left behind."""
        if self.app is None or not self.app.is_dir():
            return
        try:
            with self._exclusive():
                for leftover in self.app.glob(STAGING_PREFIX + "*"):
                    shutil.rmtree(leftover, ignore_errors=True)
                shutil.rmtree(self.app / ".update-staging", ignore_errors=True)
        except (UpdateLocked, OSError):
            pass

    def _install(self, url: str, expected_sha: str, version: str) -> None:
        # Staged inside the bundle so the final swap is a same-directory
        # rename. A fresh, uniquely named folder per attempt: it is created
        # atomically (so this fails here, before anything is changed, if the
        # bundle is gone) and no other attempt's cleanup can remove it (#256).
        self._preflight()
        staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=self.app))
        try:
            archive = staging / "update.zip"
            self._download(url, archive)
            got = _sha256(archive)
            if got != expected_sha:
                raise ValueError(f"checksum mismatch ({got[:12]}…)")
            self._run(["/usr/bin/ditto", "-x", "-k", str(archive), str(staging)],
                      check=True, capture_output=True, timeout=600)
            new_app = staging / self.app.name
            self._verify(new_app, version)
            self._swap(new_app)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._write(PENDING_FILE, {"from": self.current, "to": version,
                                   "attempts": 0, "at": time.time()})
        telemetry.event("update_restarting", severity="info",
                        detail={"from": self.current, "to": version})
        self._request_restart()

    def _team_id(self, app: Path) -> str:
        proc = self._run(["/usr/bin/codesign", "-dv", str(app)],
                         capture_output=True, text=True, timeout=60)
        for line in (proc.stderr or "").splitlines():
            if line.startswith("TeamIdentifier="):
                team = line.split("=", 1)[1].strip()
                return "" if team == "not set" else team
        return ""

    def _verify(self, new_app: Path, version: str) -> None:
        if app_version.bundle_version(new_app) != version:
            raise ValueError("downloaded bundle has the wrong version")
        exe = new_app / "Contents" / "MacOS" / self.app.stem
        if not exe.is_file():
            raise ValueError("downloaded bundle has no executable")
        current_team = self._team_id(self.app)
        if current_team:
            # A signed install only ever accepts the same team's signature.
            self._run(["/usr/bin/codesign", "--verify", "--deep", "--strict",
                       str(new_app)], check=True, capture_output=True, timeout=300)
            if self._team_id(new_app) != current_team:
                raise ValueError("downloaded bundle is signed by a different team")
        proc = self._run([str(exe), "--version"], capture_output=True,
                         text=True, timeout=180)
        if proc.returncode != 0 or version not in (proc.stdout or ""):
            raise ValueError("new version failed its start-up check")

    def _swap(self, new_app: Path) -> None:
        contents = self.app / "Contents"
        previous = self.app / "Contents.previous"
        shutil.rmtree(previous, ignore_errors=True)
        with self._bundle_lock:
            contents.rename(previous)
            try:
                (new_app / "Contents").rename(contents)
            except OSError as exc:
                try:
                    previous.rename(contents)
                except OSError as restore_exc:
                    raise OSError(f"{exc}; restoring the previous version also "
                                  f"failed: {restore_exc}") from exc
                raise

    # ── putting a missing app back (#256) ─────────────────────────────────

    def can_repair(self) -> bool:
        """Whether a missing app could be put back without a password."""
        if self.app is None or app_version.parse(self.current) is None:
            return False
        parent = self.app.parent
        return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)

    def repair(self) -> str:
        """Put a verified copy of the newest release back where the app was.

        Only when the bundle is missing or has no executable, and only where
        the member can write without a password (a user-level install in
        ~/Applications). Nothing is restarted: this process keeps running, and
        the next launch -- by launchd or by Claude starting the MCP -- finds a
        working app at the path every config points to.
        """
        problem = self.bundle_problem()
        if not problem:
            return "ok"
        if not self.can_repair():
            return "cannot_repair"
        if not self._enabled():
            return "disabled"
        info = self._fetch_versions() or {}
        latest = str(info.get("latest") or "")
        url = str(info.get("node_macos_update_url") or "")
        expected = str(info.get("node_macos_update_sha256") or "").lower()
        if app_version.parse(latest) is None or not url or len(expected) != 64:
            return "no_asset"
        try:
            with self._exclusive():
                self._repair(url, expected, latest)
        except UpdateLocked:
            return "busy"
        except Exception as exc:
            logger.warning("Could not put the missing app back: %s", exc)
            telemetry.event("app_repair_failed", severity="error",
                            detail={"app": str(self.app), "to": latest,
                                    "error": str(exc)[:300]})
            return "failed"
        self.problem = None
        logger.warning("Installed app was missing; restored %s at %s",
                       latest, self.app)
        telemetry.event("app_repaired", severity="warning",
                        detail={"app": str(self.app), "version": latest,
                                "was": problem})
        return "repaired"

    def _repair(self, url: str, expected_sha: str, version: str) -> None:
        parent = self.app.parent
        staging = Path(tempfile.mkdtemp(prefix=f".{self.app.name}.repair-",
                                        dir=parent))
        try:
            archive = staging / "update.zip"
            self._download(url, archive)
            got = _sha256(archive)
            if got != expected_sha:
                raise ValueError(f"checksum mismatch ({got[:12]}…)")
            self._run(["/usr/bin/ditto", "-x", "-k", str(archive), str(staging)],
                      check=True, capture_output=True, timeout=600)
            new_app = staging / self.app.name
            if app_version.bundle_version(new_app) != version:
                raise ValueError("downloaded bundle has the wrong version")
            exe = new_app / "Contents" / "MacOS" / self.app.stem
            if not exe.is_file():
                raise ValueError("downloaded bundle has no executable")
            proc = self._run([str(exe), "--version"], capture_output=True,
                             text=True, timeout=180)
            if proc.returncode != 0 or version not in (proc.stdout or ""):
                raise ValueError("downloaded version failed its start-up check")
            with self._bundle_lock:
                if self.app.exists():
                    # A bundle with no executable: keep it aside, never delete
                    # something we did not create until the new one is in.
                    broken = parent / f".{self.app.name}.broken"
                    shutil.rmtree(broken, ignore_errors=True)
                    self.app.rename(broken)
                    try:
                        new_app.rename(self.app)
                    except OSError:
                        broken.rename(self.app)
                        raise
                    shutil.rmtree(broken, ignore_errors=True)
                else:
                    new_app.rename(self.app)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        # No update-pending marker: this process keeps running its own
        # version, and a marker for a different one would block every later
        # update check until a restart. The restored build was already
        # verified (checksum, version, --version) and is what launchd or
        # Claude starts next; the normal updater takes over from there.

    # ── background loop ────────────────────────────────────────────────────

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True,
                         name="self-update").start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        if self._stop.wait(min(HEALTHY_AFTER_S, FIRST_CHECK_DELAY_S)):
            return
        try:
            self.mark_healthy()
        except Exception as exc:
            logger.warning("Could not finalise update: %s", exc)
        if self._stop.wait(max(0, FIRST_CHECK_DELAY_S - HEALTHY_AFTER_S)):
            return
        next_update = 0.0
        while not self._stop.is_set():
            try:
                if self.check_bundle():
                    logger.warning("Installed app repair: %s", self.repair())
                if time.monotonic() >= next_update:
                    next_update = time.monotonic() + CHECK_INTERVAL_S
                    outcome = self.check_and_install()
                    logger.info("Self-update check: %s", outcome)
            except Exception as exc:
                logger.warning("Self-update check failed: %s", exc)
            self._stop.wait(BUNDLE_CHECK_INTERVAL_S)
