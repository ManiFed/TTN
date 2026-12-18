#!/usr/bin/env python3
"""
CloudCommunicator — connects this node to the The Telescope Net cloud.

Reads config["cloud"]:
    cloud:
      enabled: true
      url: https://cloud.example.org
      node_id: ''            # blank = auto-register on first start
      api_key: ''            # blank = auto-register on first start
      heartbeat_interval: 60
      plan_poll_interval: 300
      auto_run_plans: true   # hand new plans to the schedule runner automatically
      upload_images: false   # also upload raw FITS after photometry

Behaviour:
    • registers automatically when no credentials exist; the node ID and
      pairing token live in data/cloud_state.json, while the API key lives in
      the node's own 0600 encrypted file under data/ -- never the macOS
      keychain, so no password dialog can appear (see src/credential_store.py)
    • sends heartbeats with optional local conditions from a callback
    • polls for the current observation plan; when the plan_id changes,
      invokes on_plan(items, contingencies) with node-schedule-format items
      plus the plan's contingency ladder (alternates for local gap/failure fill)
    • polls interrupts; invokes on_interrupt(item) for unacked ones, then acks
    • submit_measurement() uploads each photometry result immediately;
      failures queue to disk and retry on the heartbeat cadence

Fully optional: when cloud.enabled is false (default) nothing starts and the
node behaves exactly as before.
"""

import json
import hashlib
import keyring
import logging
import math
import random
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from src.shared_models import expand_env
from src.durable_outbox import DurableOutbox
from src import credential_store
from src.atomic_write import atomic_write_text

_PAIR_WORDS = [
    "NOVA","STAR","MOON","LENS","DOME","VEGA","LYRA","ORYX","CRAB","HALO",
    "FLUX","APEX","IRIS","MIRA","ARGO","ZETA","ARCH","BODE","COMA","DUSK",
]

def _make_pair_token() -> str:
    word = random.choice(_PAIR_WORDS)
    digits = random.randint(1000, 9999)
    return f"{word}-{digits}"

logger = logging.getLogger("cloud_communicator")

# Fleet-wide periodic loops (heartbeat, plan poll, SSE reconnect) all start
# from the same moments -- a cloud restart, a deploy, an outage ending -- and
# fixed intervals keep every node in lockstep afterwards. A small random
# spread turns that herd of simultaneous requests into a smooth trickle.
_JITTER_FRAC = 0.2


def _jittered(seconds: float) -> float:
    """*seconds* spread uniformly over +/-10% (``_JITTER_FRAC`` total width)."""
    if seconds <= 0:
        return seconds
    return seconds * (1.0 + random.uniform(-_JITTER_FRAC / 2, _JITTER_FRAC / 2))
AGENT_VERSION = "1.0.0"

def _utc_offset_hours() -> float:
    """Local UTC offset in hours, DST-aware.

    time.timezone is the *standard*-time offset; when DST is in effect the
    actual offset is time.altzone.  Using altzone avoids assuming every DST
    shift is exactly one hour (it isn't, e.g. Lord Howe Island = 30 min).
    """
    if time.daylight and time.localtime().tm_isdst > 0:
        return -time.altzone / 3600.0
    return -time.timezone / 3600.0


_STATE_FILE = Path("data") / "cloud_state.json"
_KEYRING_SERVICE = "the-telescope-node"
_KEYRING_ACCOUNT = "cloud-api-key"
_KEYRING_ACCOUNT_RECOVERY = "cloud-recovery-token"
_QUEUE_FILE = Path("data") / "cloud_upload_queue.json"
_QUEUE_MAX = 500
# Survey source lists are ~10-50 KB each, so this queue is capped by bytes
# rather than item count: ~20 MB rides out multi-day cloud outages without
# risking the disk the way an uncapped FITS backlog would.
_SURVEY_QUEUE_FILE = Path("data") / "survey_upload_queue.json"
_SURVEY_QUEUE_MAX_BYTES = 20 * 1024 * 1024
_OUTBOX_FILE = Path("data") / "node_outbox.db"


def _event_time(event: dict) -> datetime:
    try:
        return datetime.fromtimestamp(float(event["unix"]), timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return datetime.now(timezone.utc)


class CloudRejected(RuntimeError):
    """The cloud read an upload and refused it; sending it again cannot help."""


#: Statuses that mean the payload itself is unacceptable. Everything else
#: (network, 401, 429, 5xx) is worth another try.
_REFUSED_STATUSES = (400, 413, 422)


def _check_upload_response(resp) -> None:
    if resp.status_code in _REFUSED_STATUSES:
        raise CloudRejected(f"HTTP {resp.status_code}: {resp.text[:200]}")
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")


class CloudCommunicator:
    def __init__(
        self,
        config: dict,
        get_conditions: Optional[Callable[[], dict]] = None,
        on_plan: Optional[Callable[[list, dict], None]] = None,
        on_interrupt: Optional[Callable[[dict], None]] = None,
                get_telescope_specs: Optional[Callable[[], dict]] = None,
        get_state: Optional[Callable[[], dict]] = None,
        on_location: Optional[Callable[[float, float], None]] = None,
        on_dry_run: Optional[Callable[[bool], None]] = None,
        on_tonight: Optional[Callable[[dict], None]] = None,
    ) -> None:
        cloud_cfg = config.get("cloud", {})
        self._url = str(cloud_cfg.get("url", "")).rstrip("/")
        self._heartbeat_s = float(cloud_cfg.get("heartbeat_interval", 60))
        self._plan_poll_s = float(cloud_cfg.get("plan_poll_interval", 300))
        self._upload_images = bool(cloud_cfg.get("upload_images", False))
        # Live fleet: adaptive heartbeat + realtime push.
        # When the node is observing (dark/active) it heartbeats fast so its live
        # phase and any retasking arrive within seconds; idle/daytime it relaxes
        # to the slow cadence to save the fleet's request budget.
        self._heartbeat_fast_s = float(cloud_cfg.get("heartbeat_fast_interval", 5))
        # Realtime SSE gateway: separate host from the main API (own Railway
        # service). Falls back to url if unset; empty disables the SSE loop and
        # the node runs on polling alone (fully functional, just slower).
        self._realtime_url = str(cloud_cfg.get("realtime_url", "")).rstrip("/")
        self._config = config
        self._get_conditions = get_conditions
        self._get_telescope_specs = get_telescope_specs
        self._get_state = get_state
        self._on_plan = on_plan
        self._on_interrupt = on_interrupt
        self._on_location = on_location
        self._last_observer: Optional[tuple] = None
        self._on_dry_run = on_dry_run
        self._on_tonight = on_tonight
        self._tonight: dict = {}
        self._tonight_lock = threading.Lock()
        self._last_dry_run: Optional[bool] = None

        self._node_id = str(cloud_cfg.get("node_id", "") or "")
        # api_key is a secret: config carries a ${CLOUD_NODE_API_KEY} placeholder
        # that resolves from the environment.  An unset var expands to "" so the
        # node falls through to auto-registration as if no key were configured.
        self._api_key = str(expand_env(cloud_cfg.get("api_key", "")) or "")
        self._recovery_token: str = ""
        self._pair_token: str = ""
        # Credential sync in _load_state() writes credential_store_* into status;
        # initialize those fields (and a dict) before loading persisted state.
        self.status: dict = {
            "credential_store_ok": True,
            "credential_store_backend": "encrypted_file",
            "credential_store_error": None,
        }
        self._load_state()

        self._stop = threading.Event()
        self._kick = threading.Event()
        self._queue_lock = threading.Lock()
        # Serializes credential mutation (register/rekey/clear). Without this,
        # the heartbeat/plan/sse/pair threads each independently notice a
        # stale api_key at nearly the same moment and race to repair it: one
        # thread's fresh rekey rotates the shared recovery_token, so the next
        # thread's concurrent rekey attempt (still holding the pre-rotation
        # token) gets rejected and clears the credentials the first thread
        # just installed -- an unbounded reject/repair/reject thrash observed
        # live in production.
        # Re-entrant: install_credentials takes it too, and recovery calls that.
        self._creds_lock = threading.RLock()
        cloud_cfg = config.get("cloud") or {}
        self._outbox = DurableOutbox(
            _OUTBOX_FILE,
            max_bytes=int(cloud_cfg.get("outbox_max_bytes", 2 * 1024**3)))
        # One-time upgrade only. The bounded JSON files below become diagnostic
        # mirrors after SQLite exists and must never be re-imported on restart.
        if self._outbox.count("measurement") == 0:
            self._outbox.migrate_json(_QUEUE_FILE, "measurement", priority=100)
        if self._outbox.count("survey") == 0:
            self._outbox.migrate_json(_SURVEY_QUEUE_FILE, "survey", priority=95)
        self._mirror_legacy_queues()
        self._clock_samples: list[float] = []
        self._clock_reference: tuple[float, float] | None = None
        self._clock_qualified = False
        self._last_plan_id: Optional[str] = None
        self._threads: list[threading.Thread] = []
        self._register_failures = 0
        self._register_next_attempt = 0.0  # monotonic
        self._recovery_unreachable = False
        self._credential_rejections = 0

        # Status surface for the dashboard (keep credential_store_* from _load_state)
        self.status.update({
            "registered": bool(self._node_id and self._api_key),
            "node_id": self._node_id,
            "pair_token": self._pair_token,
            "last_heartbeat_ok": None,
            "last_plan_id": None,
            "plan_items": 0,
            "plan_pending_review": False,
            "queued_uploads": self._outbox.count("measurement"),
            "queued_survey_uploads": self._outbox.count("survey"),
            "outbox_bytes": self._outbox.usage_bytes(),
            "outbox_capacity_bytes": self._outbox.max_bytes,
            "clock_skew_s": None,
            "clock_qualified": self._clock_qualified,
            "error": None,
        })
        self._sync_credential_store_status()

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        if not self._url:
            logger.error("cloud.url not configured — communicator not started")
            return
        loops = [("cloud-heartbeat", self._heartbeat_loop),
                 ("cloud-plan", self._plan_loop)]
        if self._realtime_url or self._url:
            loops.append(("cloud-sse", self._sse_loop))
        if not (self._node_id and self._api_key):
            loops.append(("cloud-pair", self._pair_loop))
        for name, target in loops:
            t = threading.Thread(target=target, daemon=True, name=name)
            t.start()
            self._threads.append(t)
        logger.info("Cloud communicator started → %s", self._url)
        if not (self._node_id and self._api_key) and self._pair_token:
            print(
                "\n  ┌─────────────────────────────────────────────┐\n"
                "  │  Not yet linked to The Telescope Net.       │\n"
                "  │  Open The Telescope Net app, sign in,       │\n"
                f"  │  Connect telescope (pair: {self._pair_token:12s}) │\n"
                "  └─────────────────────────────────────────────┘\n",
                flush=True,
            )

    def stop(self) -> None:
        self._stop.set()
        logger.info("Cloud communicator stopped")

    def request_heartbeat(self) -> None:
        """Wake the heartbeat loop immediately instead of waiting out the interval.

        Call this whenever locally-known device state changes (connect,
        disconnect, reconnect) so the cloud's cached ``conditions`` — and
        anything a member's app derives from it, like "scope connected" —
        reflects reality within a second or two instead of lagging by up to
        a full heartbeat interval (60s idle, 600s at the reconnect backoff
        ceiling).
        """
        self._kick.set()

    # ── Registration ───────────────────────────────────────────────────────────

    def _telescope_payload(self) -> dict:
        """
        Build the telescope-spec portion of the registration payload.

        Ground-truth precedence: live ALPACA device (``get_telescope_specs``
        callback) overrides the spec-catalog entry resolved from the configured
        model name.  Returns only the NodeInfo/registry telescope columns.
        """
        try:
            from src.telescope_specs import lookup, derive_params
        except Exception as exc:
            logger.debug("telescope_specs unavailable: %s", exc)
            return {}

        obs = self._config.get("observatory", {})
        model = obs.get("telescope") or obs.get("telescope_model") or ""
        derived: dict = {}
        spec = lookup(model)
        if spec is not None:
            derived = derive_params(spec)

        # Live ALPACA autodetect wins where it can report a value.
        if self._get_telescope_specs is not None:
            try:
                live = self._get_telescope_specs() or {}
                if live.get("catalog_mismatch"):
                    derived = {}  # configured model is not this hardware
                derived.update({k: v for k, v in live.items() if v not in (None, "", 0, 0.0)})
            except Exception as exc:
                logger.debug("Live telescope spec callback failed: %s", exc)

        if not derived:
            return {}

        # Select the columns the cloud nodes table actually stores; filter_set
        # must be a JSON string (registry stores it verbatim).
        keys = ("tier", "telescope_model", "aperture_mm", "focal_length_mm",
                "fov_deg", "pixel_scale_arcsec", "mount_type", "max_exposure_s",
                "camera_model", "cooled_camera", "mag_bright_limit", "mag_faint_limit")
        out = {k: derived[k] for k in keys if k in derived}
        if "filter_set" in derived:
            out["filter_set"] = json.dumps(derived["filter_set"])
        return out

    def _ensure_registered(self) -> bool:
        if self._node_id and self._api_key:
            return True
        with self._creds_lock:
            return self._ensure_registered_locked()

    def _ensure_registered_locked(self) -> bool:
        if self._node_id and self._api_key:
            # Another thread registered while we were waiting for the lock.
            return True
        if self._node_id:
            # We have an identity but no key. Registering would only mint a
            # different node_id, which install_credentials refuses: that left
            # nodes retrying forever and piling up empty rows in the cloud.
            return self._recover_lost_key()

        # Back off between failed attempts (60 s → 2 min → … → 15 min) so an
        # invalid activation code doesn't hammer the API forever, while still
        # recovering quickly from a transient outage at first boot.
        now = time.monotonic()
        if now < self._register_next_attempt:
            return False

        obs = self._config.get("observatory", {})
        phot = self._config.get("photometry", {})
        cloud_cfg = self._config.get("cloud", {})
        payload = {
            "node_id":          phot.get("node_id", ""),
            "owner_name":       obs.get("observer", ""),
            "latitude":         obs.get("latitude") or 0.0,
            "longitude":        obs.get("longitude") or 0.0,
            "elevation":        obs.get("elevation", 0.0),
            "telescope_model":  obs.get("telescope", "ZWO Seestar S50"),
            "telescope_serial": obs.get("telescope_serial", ""),
            "telescope_name":   obs.get("telescope_name", ""),
            "filters":          phot.get("filter_name", "CV"),
            "utc_offset_hours": _utc_offset_hours(),
        }
        # Full telescope specs so the scheduler/photometry on the cloud knows
        # this node's optics & sensor.  Ground-truth order: live ALPACA device →
        # spec catalog (by model name) → leave to the cloud's column defaults.
        payload.update(self._telescope_payload())
        try:
            resp = self._post("/api/v1/nodes/register", payload, auth=False)
            node_id = resp["node_id"]
            api_key = resp["api_key"]
        except Exception as exc:
            logger.warning("Cloud registration failed: %s", exc)
            self.status["error"] = f"registration failed: {exc}"
            self._register_failures += 1
            backoff = min(60.0 * (2 ** min(self._register_failures - 1, 4)), 900.0)
            self._register_next_attempt = now + backoff
            if self._register_failures in (1, 5, 20):
                self._telemetry_event(
                    "registration_failed", "error",
                    {"error": str(exc)[:200],
                     "attempts": self._register_failures,
                     "retry_in_s": int(backoff)})
            return False
        self._register_failures = 0
        self._register_next_attempt = 0.0
        self.install_credentials(node_id, api_key,
                                  recovery_token=resp.get("recovery_token", ""))
        logger.info("Registered with cloud as %s (unlinked — use app Connect telescope)",
                    self._node_id)
        self._telemetry_event("registered", "info", {"node_id": self._node_id})
        return True

    def _recover_lost_key(self) -> bool:
        """Get a key back for the identity we already hold (lock held)."""
        now = time.monotonic()
        if now < self._register_next_attempt:
            return False
        self._recovery_unreachable = False
        try:
            # The keychain may only have been locked when we started.
            api_key = credential_store.get_password(_KEYRING_ACCOUNT) or ""
            recovery = self._recovery_token or credential_store.get_password(
                _KEYRING_ACCOUNT_RECOVERY) or ""
        except keyring.errors.KeyringError as exc:
            logger.warning("Could not read the credential store: %s", exc)
            api_key, recovery = "", self._recovery_token
            self._recovery_unreachable = True
        if api_key:
            self.install_credentials(self._node_id, api_key)
            return True
        # Passed straight through: a successful rekey stores the new token,
        # and a failed one reads the keychain again next time.
        if recovery and self._rekey(recovery):
            return True
        self._register_failures += 1
        self._register_next_attempt = now + min(
            60.0 * (2 ** min(self._register_failures - 1, 4)), 900.0)
        self.status["registered"] = False
        self.status["error"] = (
            "This telescope's saved sign-in was lost. Run setup again to "
            "reconnect it.")
        if self._register_failures == 1:
            logger.error("No API key or recovery token for %s — it needs to be "
                         "reconnected through setup", self._node_id)
            self._telemetry_event("credentials_lost", "error",
                                  {"node_id": self._node_id})
        return False

    @property
    def node_id(self) -> str:
        return self._node_id

    def forget_lost_identity(self) -> bool:
        """Let the node register afresh. Only for a setup the user started,
        and only once its key is gone: a working identity is never dropped.

        False means recovery could not be tried (keychain or network
        trouble), so the identity was kept and setup should be run again."""
        with self._creds_lock:
            if self._api_key or not self._node_id:
                return True
            self._register_next_attempt = 0.0  # try now, whatever the backoff
            if self._recover_lost_key():
                return True
            if self._recovery_unreachable:
                return False
            logger.warning("Starting a new identity in place of %s", self._node_id)
            self._node_id = ""
            self._recovery_token = ""
            self._register_failures = 0
            self._register_next_attempt = 0.0
            self._save_state()
            return True

    def credentials(self) -> tuple:
        """Current (node_id, api_key). Either may be "" when unregistered.

        For the local member app, which needs them to claim this node rather
        than register a duplicate. The api_key is never put in `status`,
        which the dashboard serves widely.
        """
        return self._node_id, self._api_key

    def install_credentials(self, node_id: str, api_key: str,
                             recovery_token: Optional[str] = None,
                             allow_identity_change: bool = False) -> None:
        """Install cloud credentials from the signed-in member app (or register).

        recovery_token is omitted (not cleared) when the caller doesn't have
        one to offer -- e.g. the app pushing credentials for an existing node
        doesn't know its recovery_token, and dropping a good one here would
        break self-recovery for no reason.

        Refuses to switch this node to a different node_id unless
        allow_identity_change is set. Without this guard, a caller that
        thinks it's repairing this node's own credentials but actually got
        handed a different node_id back (e.g. from a cloud-side bug) would
        silently rename this instrument's identity to someone else's --
        subsequent heartbeats/observations would be misattributed."""
        with self._creds_lock:
            node_id = str(node_id or "").strip()
            api_key = str(api_key or "").strip()
            if (self._node_id and node_id and node_id != self._node_id
                    and not allow_identity_change):
                raise ValueError(
                    f"refusing to install credentials for node_id {node_id!r}: "
                    f"this node is already identified as {self._node_id!r}")
            self._node_id = node_id
            self._api_key = api_key
            if recovery_token:
                self._recovery_token = str(recovery_token).strip()
            self._save_state()
            self.status["registered"] = bool(self._node_id and self._api_key)
            self.status["node_id"] = self._node_id
            self.status["error"] = None
            self._register_failures = 0
            self._register_next_attempt = 0.0

    def _maybe_store_recovery_token(self, token, used_key: str) -> None:
        """Keep a replacement recovery token the cloud sent with a heartbeat."""
        if not token:
            return
        with self._creds_lock:
            if self._api_key != used_key:
                return  # credentials changed while the request was in flight
            self._recovery_token = str(token)
            self._save_state()

    def _load_state(self) -> None:
        """Credentials persisted from a previous auto-registration win over
        blank config values, never over explicit ones."""
        migrated_legacy_secret = False
        try:
            state = json.loads(_STATE_FILE.read_text())
            if not (self._node_id and self._api_key):
                self._node_id = state.get("node_id", "")
                self._api_key = credential_store.get_password(_KEYRING_ACCOUNT) or ""
                # Migrate credentials written by earlier releases, then remove
                # the clear-text key from the state file on the next save.
                if not self._api_key and state.get("api_key"):
                    credential_store.set_password(_KEYRING_ACCOUNT, state["api_key"])
                    self._api_key = state["api_key"]
                    migrated_legacy_secret = True
                self._recovery_token = credential_store.get_password(
                    _KEYRING_ACCOUNT_RECOVERY) or ""
            self._pair_token = state.get("pair_token", "")
        except (OSError, ValueError) as exc:
            # Missing/corrupt cloud_state.json is not a credential-store failure.
            logger.warning("Could not load cloud_state.json: %s", exc)
        except keyring.errors.KeyringError as exc:
            logger.warning("Could not load cloud credentials from the credential store: %s", exc)
            self.status["credential_store_error"] = str(exc)
            self.status["credential_store_ok"] = False
        self._sync_credential_store_status()
        if migrated_legacy_secret:
            self._save_state()
        if not self._pair_token:
            self._pair_token = _make_pair_token()
            self._save_state()

    def _sync_credential_store_status(self) -> None:
        """Refresh status fields from credential_store (keyring / file / memory)."""
        snap = credential_store.status_snapshot()
        # Latched failure: once persistence is memory-only this session, keep
        # credential_store_ok False even if a later write appears to succeed.
        # Durable backends (keyring / encrypted_file) may clear a prior False
        # that came from a transient load/write glitch.
        if snap.get("credential_store_ok"):
            if (self.status.get("credential_store_ok", True)
                    or self.status.get("credential_store_backend") != "memory"):
                self.status["credential_store_ok"] = True
        else:
            self.status["credential_store_ok"] = False
        self.status["credential_store_backend"] = snap.get(
            "credential_store_backend", self.status.get("credential_store_backend")
        )
        # Issue #257: say why credentials are missing, not just that they are.
        self.status["credential_store_read_denied"] = bool(
            snap.get("credential_store_read_denied"))
        self.status["credential_store_problem"] = snap.get("credential_store_problem")
        err = snap.get("credential_store_error")
        if err:
            self.status["credential_store_error"] = err
        elif self.status.get("credential_store_ok", True):
            self.status["credential_store_error"] = None

    def _save_state(self) -> None:
        # API keys must never be written plaintext to cloud_state.json.
        # They go to the node's own encrypted file under data/ (never the
        # keychain, so no dialog), which keeps the same node id across restarts.
        if self._api_key:
            try:
                credential_store.set_password(_KEYRING_ACCOUNT, self._api_key)
            except keyring.errors.KeyringError as exc:
                logger.error(
                    "Could not persist cloud API key to keyring or encrypted "
                    "file fallback; it will not survive a restart and a new "
                    "node id may be minted: %s", exc)
                self.status["credential_store_ok"] = False
                self.status["credential_store_backend"] = "memory"
                self.status["credential_store_error"] = str(exc)
        if self._recovery_token:
            try:
                credential_store.set_password(
                    _KEYRING_ACCOUNT_RECOVERY, self._recovery_token)
            except keyring.errors.KeyringError as exc:
                logger.error(
                    "Could not persist cloud recovery token to keyring or "
                    "encrypted file fallback; a future revoked api_key won't "
                    "self-heal without it: %s", exc)
                self.status["credential_store_ok"] = False
                self.status["credential_store_error"] = str(exc)
        self._sync_credential_store_status()
        payload = {"node_id": self._node_id, "pair_token": self._pair_token}
        try:
            _STATE_FILE.parent.mkdir(exist_ok=True)
            atomic_write_text(_STATE_FILE, json.dumps(payload, indent=2))
        except OSError as exc:
            logger.warning("Could not persist cloud_state.json: %s", exc)

    # ── HTTP helpers ───────────────────────────────────────────────────────────

    def _headers(self) -> dict:
        return {"X-Node-Id": self._node_id, "X-Api-Key": self._api_key}

    def _maybe_report_location(self, observer: Optional[dict]) -> None:
        """Invoke on_location the first time we hear the effective observer
        location, and again whenever it changes -- e.g. a portable node
        moved to a new site and started a session there. The node agent has
        no other way to learn this; it only knows its own config-file
        coordinates otherwise."""
        if not observer or not self._on_location:
            return
        try:
            lat = float(observer["latitude"])
            lon = float(observer["longitude"])
        except (TypeError, ValueError, KeyError):
            return
        session = bool(observer.get("session"))
        current = (round(lat, 4), round(lon, 4), session)
        if current == self._last_observer:
            return
        self._last_observer = current
        try:
            if session:
                self._on_location(lat, lon, session=True)
            else:
                self._on_location(lat, lon)
        except Exception as exc:
            logger.debug("on_location callback failed: %s", exc)

    def _maybe_report_dry_run(self, dry_run) -> None:
        """Invoke on_dry_run whenever the cloud's admin dry-run flag for this
        node changes, so the local safety watchdog can start/stop ignoring
        actual sun position (see alpaca/safety_manager.py::set_dry_run)."""
        if not self._on_dry_run or dry_run is None:
            return
        enabled = bool(dry_run)
        if enabled == self._last_dry_run:
            return
        self._last_dry_run = enabled
        try:
            self._on_dry_run(enabled)
        except Exception as exc:
            logger.debug("on_dry_run callback failed: %s", exc)

    def _post(self, path: str, payload: dict, auth: bool = True) -> dict:
        import requests
        attempted_key = self._api_key
        resp = requests.post(self._url + path, json=payload,
                             headers=self._headers() if auth else {}, timeout=30)
        if auth and resp.status_code == 401:
            self._handle_unauthorized(resp, attempted_key)
        _check_upload_response(resp)
        return resp.json()

    def _get(self, path: str) -> dict:
        import requests
        attempted_key = self._api_key
        resp = requests.get(self._url + path, headers=self._headers(), timeout=30)
        if resp.status_code == 401:
            self._handle_unauthorized(resp, attempted_key)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    def _handle_unauthorized(self, resp, attempted_key: str) -> None:
        """The cloud rejects our node_id/api_key outright (as opposed to a
        transient/5xx/429 failure) — the stale credential will never start
        working again on retry. Try to recover silently first: if we hold a
        recovery_token for this exact node_id, trade it for a fresh api_key
        and keep going under the same identity (same history, no re-linking).
        Only if that's unavailable or also rejected do we fall back to
        wiping credentials and registering as a brand new, unlinked node.

        attempted_key is the api_key the failing request actually used
        (captured by the caller before sending it), not read fresh here —
        by the time a 401 comes back another thread may have already
        installed a newer, perfectly valid key, and re-checking self._api_key
        at this point would wrongly treat that fresh key as still-bad and
        tear it down."""
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if body.get("error") != "invalid node credentials":
            return
        with self._creds_lock:
            if self._api_key != attempted_key:
                # Another thread already repaired credentials since this
                # request was sent -- the failure was for the stale key.
                return
            if self._recovery_token and self._rekey():
                return
            self._clear_credentials("invalid node credentials")

    def _rekey(self, token: str = "") -> bool:
        """POST the recovery_token to trade it for a fresh api_key without
        losing node_id (see cloud/registry.py rekey_node). Deliberately not
        routed through _post()/_get() -- those call _handle_unauthorized on
        401, which would recurse back into this method."""
        import requests
        self._recovery_unreachable = False
        try:
            resp = requests.post(
                self._url + "/api/v1/nodes/rekey",
                json={"node_id": self._node_id,
                      "recovery_token": token or self._recovery_token},
                timeout=30)
        except requests.RequestException as exc:
            logger.warning("Recovery-token rekey request failed: %s", exc)
            self._recovery_unreachable = True
            return False
        if resp.status_code != 200:
            self._recovery_unreachable = (resp.status_code == 429
                                          or resp.status_code >= 500)
            logger.warning("Recovery-token rekey rejected (HTTP %d) — "
                            "falling back to fresh registration", resp.status_code)
            return False
        body = resp.json()
        self.install_credentials(self._node_id, body["api_key"],
                                  recovery_token=body.get("recovery_token", ""))
        logger.info("Recovered node %s via recovery_token — same identity, no re-linking needed",
                    self._node_id)
        self._telemetry_event("credentials_rekeyed", "info", {"node_id": self._node_id})
        return True

    def _clear_credentials(self, reason: str) -> None:
        # Back off before the next re-registration attempt (same schedule as
        # a failed /register call). Without this, a credential that gets
        # rejected again right after a fresh registration -- e.g. because the
        # keychain can't persist it and something keeps invalidating the
        # in-memory copy -- retries every heartbeat tick, hammering the API
        # in a tight wipe/re-register loop instead of backing off.
        self._credential_rejections += 1
        backoff = min(60.0 * (2 ** min(self._credential_rejections - 1, 4)), 900.0)
        self._register_next_attempt = time.monotonic() + backoff
        logger.warning("Cloud rejected stored node credentials (%s) — "
                       "clearing and re-registering in %.0fs", reason, backoff)
        self._node_id = ""
        self._api_key = ""
        self._recovery_token = ""
        credential_store.delete_password(_KEYRING_ACCOUNT)
        credential_store.delete_password(_KEYRING_ACCOUNT_RECOVERY)
        self._save_state()
        self.status["registered"] = False
        self.status["node_id"] = ""
        self.status["error"] = f"credentials rejected by cloud ({reason}) — re-registering"
        self._telemetry_event("credentials_rejected", "error", {"reason": reason})

    # ── Heartbeat loop ─────────────────────────────────────────────────────────

    def _current_state(self) -> dict:
        """Second-scale phase report for the live fleet map. Best-effort."""
        if not self._get_state:
            return {}
        try:
            return self._get_state() or {}
        except Exception as exc:
            logger.debug("State callback failed: %s", exc)
            return {}

    def _heartbeat_interval(self, state: dict) -> float:
        """Fast cadence while observing so retasking/live-state arrive within
        seconds; slow cadence when idle or in daylight to spare request budget."""
        phase = str(state.get("phase") or "").lower()
        if state.get("is_dark") or phase in (
                "slewing", "exposing", "stacking", "clouded"):
            return self._heartbeat_fast_s
        return self._heartbeat_s

    def _heartbeat_loop(self) -> None:
        was_ok: Optional[bool] = None
        while not self._stop.is_set():
            interval = self._heartbeat_s
            try:
                if self._ensure_registered():
                    conditions = {}
                    if self._get_conditions:
                        try:
                            conditions = self._get_conditions() or {}
                        except Exception as exc:
                            logger.debug("Conditions callback failed: %s", exc)
                    conditions["utc_offset_hours"] = _utc_offset_hours()
                    state = self._current_state()
                    interval = self._heartbeat_interval(state)
                    try:
                        sent_at = time.time()
                        used_key = self._api_key
                        held = self._recovery_token
                        resp = self._post("/api/v1/nodes/heartbeat",
                                          {"conditions": conditions, "state": state,
                                           "heartbeat_s": interval,
                                           "recovery_check": (hashlib.sha256(
                                               held.encode()).hexdigest()[:16]
                                               if held else ""),
                                           "clock_skew_s": self.status.get("clock_skew_s"),
                                           "clock_qualified": self._clock_qualified})
                        self._record_clock_sample(resp.get("server_time"), sent_at,
                                                  time.time())
                        self.status["last_heartbeat_ok"] = True
                        self.status["error"] = None
                        self._maybe_report_location(resp.get("observer"))
                        self._maybe_report_dry_run(resp.get("dry_run"))
                        self._maybe_store_recovery_token(
                            resp.get("recovery_token"), used_key)
                    except Exception as exc:
                        self.status["last_heartbeat_ok"] = False
                        self.status["error"] = str(exc)
                        logger.warning("Heartbeat failed: %s", exc)
                        if was_ok is not False:
                            self._telemetry_event(
                                "cloud_heartbeat_lost", "warning",
                                {"error": str(exc)[:200]})
                        was_ok = False
                    else:
                        if was_ok is False:
                            self._telemetry_event("cloud_heartbeat_restored", "info", {})
                        was_ok = True
                        self._credential_rejections = 0
                        self._flush_queue()
                        self._flush_survey_queue()
                        self._flush_telemetry_queue()
            except Exception as exc:
                # Last-resort catch-all: anything unexpected here (a malformed
                # server response, a bug in a helper) must never silently kill
                # this thread -- that orphans the node with no heartbeat and no
                # error surfaced anywhere, indistinguishable from a healthy
                # idle node until someone notices weeks later. Log it, tell
                # the cloud once dry_run/observer are trustworthy again, and
                # keep looping instead of dying.
                logger.error("Heartbeat loop: unexpected error (continuing): %s", exc,
                            exc_info=True)
                self.status["last_heartbeat_ok"] = False
                self.status["error"] = f"internal error: {exc}"
                was_ok = False
            self._wait_or_kick(interval)

    def _wait_or_kick(self, interval: float) -> None:
        """Sleep for *interval* seconds, waking early on stop() or request_heartbeat()."""
        step = 1.0
        elapsed = 0.0
        interval = _jittered(interval)
        while elapsed < interval and not self._stop.is_set() and not self._kick.is_set():
            self._stop.wait(min(step, interval - elapsed))
            elapsed += step
        self._kick.clear()

    # ── Realtime push (SSE) ─────────────────────────────────────────────────────

    def _sse_loop(self) -> None:
        """Hold a Server-Sent-Events connection to the realtime gateway.

        Events are pure signals: on 'plan'/'interrupt'/'retask' we immediately
        run the normal authenticated poll, so content is always fetched over the
        main API and the stream is never trusted for payloads. If the stream is
        unavailable the node loses nothing — the plan/interrupt polling loop is
        the correctness path; this just collapses its latency to ~1 s.
        """
        import requests
        base = self._realtime_url or self._url
        backoff = 3.0
        last_id = 0
        while not self._stop.is_set():
            if not (self._node_id and self._api_key):
                self._stop.wait(5)
                continue
            try:
                params = {"node_id": self._node_id, "api_key": self._api_key}
                headers = {"Accept": "text/event-stream"}
                if last_id:
                    headers["Last-Event-ID"] = str(last_id)
                with requests.get(base + "/api/v1/stream", params=params,
                                  headers=headers, stream=True,
                                  timeout=(10, 65)) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    backoff = 3.0  # connected — reset backoff
                    for raw in resp.iter_lines():
                        if self._stop.is_set():
                            return
                        if not raw:
                            continue
                        # text/event-stream carries no charset, so requests
                        # yields bytes; decode defensively either way.
                        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                        if line.startswith("id:"):
                            try:
                                last_id = int(line[3:].strip())
                            except ValueError:
                                pass
                        elif line.startswith("event:"):
                            self._on_sse_event(line[6:].strip())
            except Exception as exc:
                logger.debug("SSE connection dropped: %s", exc)
                self._stop.wait(_jittered(backoff))
                backoff = min(backoff * 2, 60.0)

    def _on_sse_event(self, kind: str) -> None:
        """React to a push signal by fetching over the authenticated main API."""
        try:
            if kind in ("plan", "retask"):
                # Tonight first: if the member has stood the node down, there
                # is no point fetching a plan it must not run.
                self._poll_tonight()
                self._poll_plan()
                self._poll_interrupts()
            elif kind == "interrupt":
                self._poll_interrupts()
            elif kind == "config":
                self._poll_config_patches()
        except Exception as exc:
            logger.debug("SSE-triggered poll (%s) failed: %s", kind, exc)

    @staticmethod
    def _telemetry_event(name: str, severity: str, detail: dict) -> None:
        """Record a structured event without creating an import cycle at load."""
        try:
            from src import telemetry
            telemetry.event(name, severity=severity, detail=detail)
        except Exception:
            pass

    # ── Pairing loop (pre-registration only) ──────────────────────────────────

    def _pair_loop(self) -> None:
        """Poll the cloud for credentials pushed by the signed-in member app."""
        while not self._stop.is_set():
            if self._node_id and self._api_key:
                break  # already registered — exit this loop
            try:
                import requests
                resp = requests.get(
                    self._url + f"/api/v1/nodes/pair/{self._pair_token}",
                    timeout=15,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    node_id = data.get("node_id")
                    api_key = data.get("api_key")
                    if node_id and api_key:
                        # The member pushed these on purpose; with no key of
                        # our own there is no working identity to protect.
                        # Locked so a recovery in flight cannot land its
                        # key on the identity we are about to install.
                        with self._creds_lock:
                            if not self._api_key:
                                self.install_credentials(
                                    node_id, api_key,
                                    allow_identity_change=True)
                                logger.info(
                                    "Credentials received via pairing → %s",
                                    node_id)
                        break
            except Exception as exc:
                logger.debug("Pair poll failed: %s", exc)
            self._stop.wait(30)

    # ── Plan / interrupt polling ───────────────────────────────────────────────

    def _plan_loop(self) -> None:
        while not self._stop.is_set():
            if self._node_id and self._api_key:
                # Tonight leads: everything below is about what to observe,
                # and this decides whether to observe at all.
                try:
                    self._poll_tonight()
                except Exception as exc:
                    logger.debug("Tonight poll failed: %s", exc)
                try:
                    self._poll_plan()
                except Exception as exc:
                    logger.warning("Plan poll failed: %s", exc)
                try:
                    self._poll_interrupts()
                except Exception as exc:
                    logger.debug("Interrupt poll failed: %s", exc)
                try:
                    self._poll_config_patches()
                except Exception as exc:
                    logger.debug("Config patch poll failed: %s", exc)
            self._stop.wait(_jittered(self._plan_poll_s))

    def _record_clock_sample(self, server_time: str, sent_at: float,
                             received_at: float) -> None:
        if not server_time:
            return
        try:
            server = datetime.fromisoformat(str(server_time).replace("Z", "+00:00"))
            if server.tzinfo is None:
                server = server.replace(tzinfo=timezone.utc)
            midpoint = (sent_at + received_at) / 2.0
            skew = midpoint - server.timestamp()
        except (TypeError, ValueError):
            return
        monotonic_now = time.monotonic()
        if self._clock_reference is not None:
            wall_delta = received_at - self._clock_reference[0]
            mono_delta = monotonic_now - self._clock_reference[1]
            if abs(wall_delta - mono_delta) > 5.0:
                self._clock_samples.clear()
                self._clock_qualified = False
                self._telemetry_event("clock_jump", "error",
                                      {"wall_delta_s": wall_delta, "monotonic_delta_s": mono_delta})
        self._clock_reference = (received_at, monotonic_now)
        self._clock_samples = (self._clock_samples + [skew])[-4:]
        self._clock_qualified = (len(self._clock_samples) >= 2
                                 and all(abs(v) <= 30.0 for v in self._clock_samples[-2:])
                                 and abs(self._clock_samples[-1] - self._clock_samples[-2]) <= 30.0)
        self.status["clock_skew_s"] = round(skew, 3)
        self.status["clock_qualified"] = self._clock_qualified
        if abs(skew) > 60.0:
            self._telemetry_event("clock_skew", "error", {"skew_s": round(skew, 3)})

    def outbox_at_capacity(self) -> bool:
        """Backpressure gate used before starting another offline item."""
        used = self._outbox.usage_bytes()
        self.status["outbox_bytes"] = used
        return used >= self._outbox.max_bytes

    def invalidate_clock_trust(self, reason: str = "clock jump") -> None:
        self._clock_qualified = False
        self._clock_samples.clear()
        self.status["clock_qualified"] = False
        self._telemetry_event("clock_jump", "error", {"reason": reason})

    def rearm_plan_delivery(self) -> None:
        """Allow the current cloud plan to be delivered again on the next poll.

        ``_poll_plan`` consumes a plan_id into ``_last_plan_id`` before calling
        ``on_plan``. When the dashboard refuses that plan (e.g. AAVSO preflight
        not ready), clear the consumed id so fixing config.yaml and waiting for
        the next poll retries the same plan instead of silently dropping it.
        """
        self._last_plan_id = None

    def force_redeliver_current_plan(self) -> dict:
        """Clear the plan-id latch and re-fetch / deliver the cloud plan now.

        After a local schedule cancel the cloud still holds the accepted night's
        items, but ``_last_plan_id`` suppresses redelivery and
        ``tonight_accept`` is idempotent — so the local runner stays empty
        (issue #67). Owners without an admin key need this non-admin resync.
        """
        previous = self._last_plan_id
        self._last_plan_id = None
        self.status["plan_pending_review"] = False
        try:
            self._poll_plan()
        except Exception:
            logger.exception("force_redeliver_current_plan failed")
            return {
                "ok": False,
                "error": "Failed to resync plan from cloud",
                "previous_plan_id": previous,
                "plan_id": self._last_plan_id,
                "plan_items": int(self.status.get("plan_items") or 0),
            }
        return {
            "ok": True,
            "previous_plan_id": previous,
            "plan_id": self.status.get("last_plan_id") or self._last_plan_id,
            "plan_items": int(self.status.get("plan_items") or 0),
            "schedule_running": False,
        }


    def _poll_plan(self) -> None:
        data = self._get("/api/v1/plan")
        plan = data.get("plan")
        if not plan:
            return
        plan_id = plan.get("plan_id")
        self.status["last_plan_id"] = plan_id
        self.status["plan_items"] = len(plan.get("items", []))
        if plan_id == self._last_plan_id:
            return
        self._last_plan_id = plan_id
        items = plan.get("items", [])
        contingencies = plan.get("contingencies") or {}
        logger.info("New plan from cloud: %s (%d items, %d alternates, night %s)",
                    plan_id, len(items), len(contingencies.get("alternates", [])),
                    plan.get("night", "?"))
        if self._on_plan and items:
            try:
                self._on_plan(items, contingencies)
            except Exception as exc:
                logger.error("on_plan callback raised: %s", exc)

    def _poll_config_patches(self) -> None:
        data = self._get("/api/v1/nodes/config-patches")
        patches = data.get("patches") or []
        if not patches:
            return
        from src.config_patch import apply_config_patch
        import yaml

        for entry in patches:
            patch_id = entry.get("id")
            patch = entry.get("patch") or {}
            if not patch_id or not patch:
                continue
            try:
                apply_config_patch(patch)
                self._post(
                    f"/api/v1/nodes/config-patches/{patch_id}/ack",
                    {"ok": True},
                )
                try:
                    with open("config.yaml") as fh:
                        self._config = yaml.safe_load(fh) or {}
                except Exception:
                    pass
                logger.info("Applied cloud config patch %s", patch_id)
            except Exception as exc:
                logger.warning("Config patch %s failed: %s", patch_id, exc)
                try:
                    self._post(
                        f"/api/v1/nodes/config-patches/{patch_id}/ack",
                        {"ok": False, "error": str(exc)},
                    )
                except Exception:
                    pass

    def _poll_interrupts(self) -> None:
        data = self._get("/api/v1/interrupts")
        for item in data.get("interrupts", []):
            if item.get("acked"):
                continue
            logger.warning("Cloud interrupt: %s (%s)",
                           item.get("name"), item.get("reason", ""))
            if self._on_interrupt:
                try:
                    self._on_interrupt(item)
                except Exception as exc:
                    logger.error("on_interrupt callback raised: %s", exc)
            try:
                self._post(f"/api/v1/interrupts/{item['id']}/ack", {})
            except Exception as exc:
                logger.debug("Interrupt ack failed: %s", exc)

    def _poll_tonight(self) -> None:
        """Fetch tonight's intent: whether to observe, and what shape the run has.

        Polled on the heartbeat and on any 'retask' push, so a member standing
        their telescope down is acted on in about a second rather than at the
        next plan poll. The callback fires only on a change, and specifically
        on the observing/not-observing transition -- re-cancelling an already
        cancelled night on every poll would fight the scheduler.
        """
        try:
            data = self._get("/api/v1/nodes/tonight")
        except Exception as exc:
            # A node that cannot reach the cloud keeps observing on its last
            # known intent. Going dark on a network blip would cost a night.
            logger.debug("Tonight poll failed: %s", exc)
            return
        if not isinstance(data, dict) or not data.get("night"):
            return

        with self._tonight_lock:
            previous = dict(self._tonight)
            self._tonight = data

        was_observing = previous.get("observing")
        now_observing = bool(data.get("observing"))
        changed = (was_observing != now_observing
                   or previous.get("status") != data.get("status"))
        if not changed or not self._on_tonight:
            return

        logger.info("Tonight (%s): observing=%s — %s",
                    data.get("status"), now_observing, data.get("reason", ""))
        try:
            self._on_tonight(data)
        except Exception as exc:
            logger.error("on_tonight callback raised: %s", exc)

    def active_tonight(self) -> dict:
        """Tonight's intent as last fetched. Empty before the first poll."""
        with self._tonight_lock:
            return dict(self._tonight)

    def observing_tonight(self) -> bool:
        """Whether this node should be observing right now.

        Defaults to True before the first successful poll: a node that has not
        yet heard from the cloud should behave as it always has, and its own
        SafetyManager still governs whether it is safe to open.
        """
        with self._tonight_lock:
            if not self._tonight:
                return True
            return bool(self._tonight.get("observing"))

    # ── Measurement upload ─────────────────────────────────────────────────────

    def submit_measurement(self, measurement: dict,
                           conditions: Optional[dict] = None,
                           fits_path: Optional[str] = None) -> bool:
        """Upload one photometry result immediately. On failure, queue to disk
        for retry on the heartbeat cadence. Returns True when delivered now."""
        payload = {"measurement": measurement, "conditions": conditions or {}}
        if not (self._node_id and self._api_key):
            self._enqueue(payload)
            return False
        try:
            reply = self._post("/api/v1/measurements", payload)
            if (reply or {}).get("rejected"):
                raise CloudRejected(str(reply.get("error") or "rejected"))
            logger.info("Measurement uploaded to cloud: %s mag=%.3f",
                        measurement.get("target_name", "?"),
                        measurement.get("magnitude", 0.0))
        except CloudRejected as exc:
            logger.error("The cloud refused a measurement of %s: %s",
                         measurement.get("target_name", "?"), exc)
            self._outbox.enqueue("measurement_refused", payload, priority=40)
            return False
        except Exception as exc:
            logger.warning("Measurement upload failed — queued for retry: %s", exc)
            queued = dict(payload)
            if fits_path:
                queued["_raw_fits_path"] = str(fits_path)
            self._enqueue(queued)
            return False
        if fits_path and self._upload_images:
            self._upload_fits(fits_path)
        return True

    def submit_survey(self, frame: dict, sources: list) -> bool:
        """Upload one frame's full-frame survey source list, gzip-compressed.

        On failure the payload queues to its own byte-capped disk queue and
        retries on the heartbeat cadence. Returns True when delivered now."""
        payload = {"frame": frame, "sources": sources}
        if not (self._node_id and self._api_key):
            self._enqueue_survey(payload)
            return False
        try:
            self._post_survey(payload)
            logger.info("Survey uploaded to cloud: %d sources from %s",
                        len(sources), frame.get("fits_file", "?"))
        except Exception as exc:
            logger.warning("Survey upload failed — queued for retry: %s", exc)
            self._enqueue_survey(payload)
            return False
        return True

    def _post_survey(self, payload: dict) -> None:
        import gzip
        import requests
        public = dict(payload)
        public.pop("_raw_fits_path", None)
        if isinstance(public.get("frame"), dict):
            public["frame"] = dict(public["frame"])
            public["frame"].pop("_raw_fits_path", None)
        body = gzip.compress(json.dumps(public).encode("utf-8"))
        headers = dict(self._headers())
        headers["Content-Type"] = "application/json"
        headers["Content-Encoding"] = "gzip"
        resp = requests.post(self._url + "/api/v1/survey", data=body,
                             headers=headers, timeout=60)
        _check_upload_response(resp)

    def update_location(self, lat: float, lon: float, elevation: float) -> bool:
        """Tell the registry the node's corrected fixed site, so scheduling
        and the heartbeat's observer stop using the old one."""
        site = {"latitude": lat, "longitude": lon, "elevation": elevation}
        self._config.setdefault("observatory", {}).update(site)
        if not (self._node_id and self._api_key):
            return False
        try:
            self._post("/api/v1/nodes/location", site)
            return True
        except Exception as exc:
            logger.warning("Location update failed: %s", exc)
            return False

    def submit_characterization(self, report: dict) -> bool:
        """Report measured optics (pixel scale, FOV, FWHM, limiting mag) to
        the registry. Best-effort: the next report follows in ~25 solved
        frames, so failures are logged rather than queued."""
        if not (self._node_id and self._api_key):
            return False
        try:
            self._post("/api/v1/nodes/characterization", report)
            logger.info("Characterization reported: %s",
                        {k: v for k, v in report.items()
                         if k not in ("window_frames",)})
            return True
        except Exception as exc:
            logger.warning("Characterization report failed: %s", exc)
            return False

    def submit_incident(self, event: dict) -> None:
        """Forward one structured telemetry event to the cloud incident API.

        Failures enter the low-priority SQLite outbox. Science records can
        evict this telemetry if the configured byte budget becomes tight.
        """
        payload = {
            "incident_type": event.get("event", "unknown"),
            "severity": event.get("severity", "info"),
            "target_name": event.get("target", ""),
            "detail": event.get("detail") or {},
            "idempotency_key": hashlib.sha256(json.dumps(
                event, sort_keys=True, separators=(",", ":"), default=str
            ).encode()).hexdigest(),
            # The event's own time, so a queued-then-flushed event keeps it.
            "occurred_at": _event_time(event).isoformat(),
        }
        if not (self._node_id and self._api_key):
            self._outbox.enqueue("telemetry", payload, priority=20)
            return
        try:
            self._post("/api/v1/incidents", payload)
        except Exception:
            self._outbox.enqueue("telemetry", payload, priority=20)

    def _flush_telemetry_queue(self, max_items: int = 50,
                               max_seconds: float = 10.0) -> None:
        deadline = time.monotonic() + max_seconds
        for row in self._outbox.peek("telemetry", max_items):
            if time.monotonic() >= deadline:
                break
            try:
                self._post("/api/v1/incidents", row["payload"])
            except CloudRejected as exc:
                self._set_aside(row, exc)
                continue
            except Exception:
                self._outbox.failed(row["id"])
                break
            self._outbox.ack(row["id"])

    def upload_aavso_txt(self, txt_path: str) -> None:
        """Upload an AAVSO Extended File Format .txt to the cloud for later email submission."""
        try:
            import requests as _req
            from pathlib import Path
            with open(txt_path, "rb") as fh:
                resp = _req.post(
                    self._url + "/api/v1/aavso-files",
                    files={"file": (Path(txt_path).name, fh, "text/plain")},
                    headers=self._headers(), timeout=30)
            if resp.status_code == 200:
                logger.info("AAVSO file uploaded to cloud: %s", Path(txt_path).name)
            else:
                logger.warning("AAVSO file upload returned HTTP %d", resp.status_code)
        except Exception as exc:
            logger.warning("AAVSO file upload failed: %s", exc)

    def _upload_fits(self, fits_path: str) -> None:
        try:
            import requests
            with open(fits_path, "rb") as fh:
                resp = requests.post(
                    self._url + "/api/v1/images",
                    files={"file": (Path(fits_path).name, fh)},
                    headers=self._headers(), timeout=120)
            if resp.status_code == 200:
                logger.info("Raw FITS uploaded: %s", Path(fits_path).name)
            else:
                logger.warning("FITS upload returned HTTP %d", resp.status_code)
        except Exception as exc:
            logger.warning("FITS upload failed: %s", exc)

    # ── Disk-backed retry queue ────────────────────────────────────────────────

    def _load_queue(self) -> list:
        rows = [r["payload"] for r in self._outbox.peek("measurement", 100000)]
        return rows[-_QUEUE_MAX:]  # compatibility view; SQLite retains the full backlog

    def _save_queue(self, queue: list) -> None:
        self._outbox.clear("measurement")
        for payload in queue:
            self._outbox.enqueue("measurement", payload, priority=100)
        self._mirror_legacy_queues()

    def _enqueue(self, payload: dict) -> None:
        with self._queue_lock:
            measurement = payload.get("measurement") or {}
            identity = (measurement.get("idempotency_key") or "measurement:" +
                        hashlib.sha256(json.dumps(
                            payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
            self._outbox.enqueue("measurement", payload, priority=100,
                                 idempotency_key=str(identity))
            self.status["queued_uploads"] = self._outbox.count("measurement")
            self.status["outbox_bytes"] = self._outbox.usage_bytes()
            if self.status["queued_uploads"] > _QUEUE_MAX:
                self._telemetry_event("upload_queue_overflow", "warning",
                                      {"sqlite_retained": self.status["queued_uploads"],
                                       "legacy_view": _QUEUE_MAX})
            self._mirror_legacy_queues()

    def _set_aside(self, row: dict, reason: Exception) -> None:
        """Take a refused upload out of the retry queue so the rest can go.

        Kept on disk under ``<topic>_refused`` for inspection, at a priority the
        outbox may prune, so it is never mistaken for work still to be sent.
        """
        logger.error("The cloud refused a queued %s upload; setting it aside: %s",
                     row["topic"], reason)
        self._outbox.set_aside(row["id"])

    def _flush_queue(self, max_items: int = 25, max_seconds: float = 60.0) -> None:
        """Retry queued uploads, time-boxed.

        Bounded per heartbeat cycle so draining a deep backlog after a long
        outage cannot monopolise the heartbeat thread (500 items × 30 s
        timeouts used to stall heartbeats for hours).  Stops at the first
        failure — if one upload fails the rest will too.
        """
        with self._queue_lock:
            rows = self._outbox.peek("measurement", max_items)
            if not rows:
                return
            deadline = time.monotonic() + max_seconds
            sent = 0
            for row in rows:
                if time.monotonic() >= deadline:
                    break
                try:
                    public = dict(row["payload"])
                    public.pop("_raw_fits_path", None)
                    reply = self._post("/api/v1/measurements", public)
                    if (reply or {}).get("rejected"):
                        raise CloudRejected(str(reply.get("error") or "rejected"))
                except CloudRejected as exc:
                    self._set_aside(row, exc)
                    continue
                except Exception:
                    self._outbox.failed(row["id"])
                    break
                self._outbox.ack(row["id"])
                sent += 1
            if sent:
                logger.info("Flushed %d queued measurement(s) to cloud", sent)
            self.status["queued_uploads"] = self._outbox.count("measurement")
            self._mirror_legacy_queues()

    # ── Survey upload queue (byte-capped) ─────────────────────────────────────

    def _load_survey_queue(self) -> list:
        return [r["payload"] for r in self._outbox.peek("survey", 100000)]

    def _save_survey_queue(self, queue: list) -> None:
        self._outbox.clear("survey")
        for payload in queue:
            self._outbox.enqueue("survey", payload, priority=95)
        self._mirror_legacy_queues()

    def _enqueue_survey(self, payload: dict) -> None:
        with self._queue_lock:
            frame = payload.get("frame") or {}
            identity = f"{self._node_id}:{frame.get('fits_file','')}:{frame.get('bjd','')}"
            self._outbox.enqueue("survey", payload, priority=95,
                                 idempotency_key=identity)
            self.status["queued_survey_uploads"] = self._outbox.count("survey")
            self.status["outbox_bytes"] = self._outbox.usage_bytes()
            self._mirror_legacy_queues()

    def _flush_survey_queue(self, max_items: int = 10,
                            max_seconds: float = 30.0) -> None:
        """Retry queued survey uploads, time-boxed like _flush_queue."""
        with self._queue_lock:
            rows = self._outbox.peek("survey", max_items)
            if not rows:
                return
            deadline = time.monotonic() + max_seconds
            sent = 0
            for row in rows:
                if time.monotonic() >= deadline:
                    break
                try:
                    self._post_survey(row["payload"])
                except CloudRejected as exc:
                    self._set_aside(row, exc)
                    continue
                except Exception:
                    self._outbox.failed(row["id"])
                    break
                self._outbox.ack(row["id"])
                sent += 1
            if sent:
                logger.info("Flushed %d queued survey frame(s) to cloud", sent)
            self.status["queued_survey_uploads"] = self._outbox.count("survey")
            self._mirror_legacy_queues()

    def _mirror_legacy_queues(self) -> None:
        """Keep bounded JSON diagnostics while SQLite remains authoritative.

        This also makes upgrades reversible: older agents can inspect the tail
        without imposing their former record ceiling on retained science data.
        """
        try:
            measurements = [r["payload"] for r in self._outbox.peek("measurement", 100000)]
            if len(measurements) > _QUEUE_MAX:
                measurements = measurements[-_QUEUE_MAX:]
            surveys = [r["payload"] for r in self._outbox.peek("survey", 100000)]
            kept, used = [], 2
            for payload in reversed(surveys):
                size = len(json.dumps(payload, separators=(",", ":")).encode("utf-8")) + 1
                if used + size > _SURVEY_QUEUE_MAX_BYTES:
                    continue
                kept.append(payload)
                used += size
            kept.reverse()
            if len(kept) < len(surveys):
                self._telemetry_event("survey_queue_overflow", "warning",
                                      {"sqlite_retained": len(surveys),
                                       "legacy_view": len(kept)})
            for path, value in ((_QUEUE_FILE, measurements), (_SURVEY_QUEUE_FILE, kept)):
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(json.dumps(value, separators=(",", ":")))
                tmp.replace(path)
        except Exception as exc:
            logger.debug("Could not refresh legacy queue mirror: %s", exc)
