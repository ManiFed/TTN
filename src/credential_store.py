"""Node cloud credentials, kept in a file the member owns. No keychain prompts.

The node's cloud API key and recovery token live in an encrypted file under
the agent's data directory (``data/credentials.enc``, key in
``data/.node_credential_key``; both mode 0600, in the member's own
``~/Library/Application Support/TelescopeNet/NodeAgent``). Nothing about
reading or writing them can put a password dialog in front of the member.

Why not the macOS keychain: earlier releases wrote these secrets with the
``keyring`` library, and in the field that produced exactly the dialogs a
non-technical member cannot get past. A process started by the installer
(root, or ``sudo -u`` with root's HOME) resolved the *System* keychain as its
default, so a later read asked "The Telescope Net wants to use the 'System'
keychain" for an administrator name and password (#257). Every self-update
also changes the code signature the login-keychain item's access list
remembers, which brings up "wants to use your confidential information" on
the next read. Denying either left the node signed out.

Older installs may still hold a secret only in the keychain. The first time
such an account is asked for and the file has no copy, it is read from the
keychain once with keychain user interaction switched off for this process
(``SecKeychainSetUserInteractionAllowed(false)``), so macOS answers or refuses
without showing anything, copied into the file, and removed from the keychain.
A refusal is reported in plain words (``read_problem``) and the node signs in
again; it never asks.

Secrets are never written in cleartext to ``cloud_state.json``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import keyring
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("credential_store")

_SERVICE = "the-telescope-node"
# Relative to the agent's working directory, which main_service sets to the
# per-user data directory before anything reads a credential.
_FILE_DIR = Path("data")
_KEY_PATH = _FILE_DIR / ".node_credential_key"
_STORE_PATH = _FILE_DIR / "credentials.enc"

# macOS Security.framework: errSecInvalidOwnerEdit
_KEYCHAIN_DENIED_RE = re.compile(
    r"(-61\b|errSecInvalidOwnerEdit|Unknown Error|not permitted|"
    r"User interaction is not allowed|interaction not allowed|"
    r"SecKeychain|write.?denied)",
    re.IGNORECASE,
)
# A keychain *read* refused by the member or by macOS (issue #257): the
# "wants to use the System keychain" prompt cancelled is -128
# (errSecUserCanceled); a wrong password is -25293 (errSecAuthFailed);
# -25308 (errSecInteractionNotAllowed) is what a read returns once this
# process has switched keychain dialogs off and macOS would have needed one.
_KEYCHAIN_READ_DENIED_RE = re.compile(
    r"(-128\b|errSecUserCanceled|Access Denied|cancel|-25293\b|"
    r"errSecAuthFailed|-25308\b|interaction (is )?not allowed)",
    re.IGNORECASE,
)

_lock = threading.RLock()
_backend: str = "encrypted_file"  # encrypted_file | keyring | memory
_last_error: Optional[str] = None
# Issue #257: once a legacy keychain read is refused, this process stops
# asking the keychain at all.
_read_denied: bool = False
# Accounts the keychain refused that have no file copy either.
_unreadable: set = set()
# Accounts already looked up in the legacy keychain this process (found
# nothing, or moved), so a missing secret costs one keychain lookup, not one
# per heartbeat.
_legacy_checked: set = set()
_keychain_ui_disabled: bool = False
# The cloud API key is what makes the node signed in. The recovery token is
# optional (install_credentials() accepts credentials without one), so an
# unreadable recovery token is reported separately and never means signed out.
API_KEY_ACCOUNT = "cloud-api-key"
RECOVERY_TOKEN_ACCOUNT = "cloud-recovery-token"


def service_name() -> str:
    return _SERVICE


def backend() -> str:
    return _backend


def last_error() -> Optional[str]:
    return _last_error


def store_path() -> Path:
    """Where the secrets live (absolute, for status and docs)."""
    return _STORE_PATH.resolve()


def is_keychain_denied(exc: BaseException) -> bool:
    """True when the failure looks like macOS keychain write denial (-61)."""
    text = str(exc)
    if getattr(exc, "errno", None) == -61:
        return True
    return bool(_KEYCHAIN_DENIED_RE.search(text))


def is_keychain_read_denied(exc: BaseException) -> bool:
    """True when a keychain read was refused, not merely empty (#257)."""
    return bool(_KEYCHAIN_READ_DENIED_RE.search(str(exc)))


def _set_error(msg: Optional[str]) -> None:
    global _last_error
    _last_error = msg


def _set_backend(name: str) -> None:
    global _backend
    _backend = name


def disable_keychain_ui() -> bool:
    """Make every keychain call in this process fail instead of prompting.

    macOS only; a no-op elsewhere. Returns whether dialogs are now off. The
    ``keyring`` macOS backend calls Security.framework in-process, so this
    per-process switch covers it: a read that would need the member's
    password returns errSecInteractionNotAllowed (-25308) instead.
    """
    global _keychain_ui_disabled
    if _keychain_ui_disabled:
        return True
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        import ctypes.util
        path = (ctypes.util.find_library("Security")
                or "/System/Library/Frameworks/Security.framework/Security")
        security = ctypes.CDLL(path)
        fn = security.SecKeychainSetUserInteractionAllowed
        fn.argtypes = [ctypes.c_ubyte]
        fn.restype = ctypes.c_int32
        status = fn(0)
    except (OSError, AttributeError) as exc:
        logger.debug("Could not switch keychain dialogs off: %s", exc)
        return False
    if status != 0:
        logger.debug("SecKeychainSetUserInteractionAllowed returned %s", status)
        return False
    _keychain_ui_disabled = True
    return True


def _write_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` atomically, readable by this user only.

    The file is created 0600 from the start (no window where another account
    could read it), then renamed over the old one.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _ensure_dir() -> None:
    _FILE_DIR.mkdir(exist_ok=True)
    try:
        os.chmod(_FILE_DIR, 0o700)
    except OSError:
        pass


def _ensure_fernet() -> Fernet:
    _ensure_dir()
    if _KEY_PATH.exists():
        key = _KEY_PATH.read_bytes().strip()
        try:
            if _KEY_PATH.stat().st_mode & 0o077:
                os.chmod(_KEY_PATH, 0o600)
        except OSError:
            pass
        try:
            return Fernet(key)
        except ValueError as exc:
            # A damaged key file would fail every save from now on. What it
            # protected cannot be decrypted any more anyway, so set it aside
            # (kept for diagnosis) and start a fresh one; the node signs in
            # again or recovers with its recovery token.
            aside = _KEY_PATH.with_name(
                f"{_KEY_PATH.name}.corrupt-{int(time.time())}")
            logger.warning("Credential key file is damaged (%s); moved it to "
                           "%s and made a new one", exc, aside.name)
            os.replace(_KEY_PATH, aside)
    key = Fernet.generate_key()
    _write_private(_KEY_PATH, key + b"\n")
    return Fernet(key)


def _read_file_store() -> dict:
    if not _STORE_PATH.exists():
        return {}
    try:
        f = _ensure_fernet()
        raw = f.decrypt(_STORE_PATH.read_bytes())
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, InvalidToken, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Could not read encrypted credential file: %s", exc)
        return {}


def _write_file_store(data: dict) -> None:
    f = _ensure_fernet()
    payload = json.dumps(data, indent=None, sort_keys=True).encode("utf-8")
    _write_private(_STORE_PATH, f.encrypt(payload))


def _file_get(account: str) -> Optional[str]:
    with _lock:
        data = _read_file_store()
        val = data.get(account)
        return str(val) if val else None


def _file_set(account: str, password: str) -> None:
    with _lock:
        data = _read_file_store()
        data[account] = password
        _write_file_store(data)


def _file_delete(account: str) -> None:
    with _lock:
        data = _read_file_store()
        if account in data:
            del data[account]
            if data:
                _write_file_store(data)
            elif _STORE_PATH.exists():
                try:
                    _STORE_PATH.unlink()
                except OSError:
                    pass


def _legacy_keychain_delete(account: str, service: str) -> None:
    """Best-effort removal of an old keychain copy; never prompts."""
    disable_keychain_ui()
    try:
        keyring.delete_password(service, account)
    except keyring.errors.KeyringError:
        pass
    except Exception as exc:  # a broken backend must not break sign-in
        logger.debug("Could not remove keychain copy of %s: %s", account, exc)


def _legacy_keychain_read(account: str, service: str) -> tuple[Optional[str], bool]:
    """One silent look in the keychain for a secret an older release left there.

    Returns (value, definitive): definitive is False for a transient error,
    so the next call may look again.
    """
    global _read_denied
    disable_keychain_ui()
    try:
        return keyring.get_password(service, account), True
    except keyring.errors.NoKeyringError as exc:
        # No keychain at all (a headless Linux node): nothing to migrate.
        logger.debug("No keyring to migrate %s from: %s", account, exc)
        return None, True
    except keyring.errors.KeyringError as exc:
        logger.warning("Keychain read for %s failed: %s", account, exc)
        _set_error(str(exc))
        if is_keychain_read_denied(exc):
            with _lock:
                _read_denied = True
            _set_error(
                f"An older version of the node saved its credentials in the "
                f"macOS keychain, and macOS would not hand them over without "
                f"a password dialog ({exc}). The node never shows that "
                "dialog; it uses its own file under data/ instead.")
            return None, True
        return None, False
    except Exception as exc:  # e.g. no backend at all on a headless Linux box
        logger.debug("Keychain unavailable for %s: %s", account, exc)
        return None, True


def get_password(account: str, *, service: str = _SERVICE) -> Optional[str]:
    """Load a secret from the node's own file; move a legacy keychain copy once."""
    file_val = _file_get(account)
    if file_val:
        _unreadable.discard(account)
        _set_backend("encrypted_file")
        return file_val
    if _read_denied or account in _legacy_checked:
        return _missing(account)
    keyring_val, definitive = _legacy_keychain_read(account, service)
    if keyring_val:
        try:
            _file_set(account, keyring_val)
        except (OSError, ValueError, InvalidToken) as exc:
            # Keep working from the keychain value this run; try again later.
            logger.warning("Could not move %s out of the keychain: %s",
                           account, exc)
            _set_error(f"Could not save credentials to {_STORE_PATH}: {exc}")
            _set_backend("keyring")
            return keyring_val
        with _lock:
            _legacy_checked.add(account)
        _legacy_keychain_delete(account, service)
        logger.info("Moved %s from the macOS keychain to %s", account,
                    _STORE_PATH)
        _set_backend("encrypted_file")
        return keyring_val
    if definitive:
        with _lock:
            _legacy_checked.add(account)
    return _missing(account)


def _missing(account: str) -> Optional[str]:
    if _read_denied and account not in _unreadable:
        _unreadable.add(account)
        logger.error(
            "The keychain would not release %s without a password dialog and "
            "there is no copy in the node's own file, so the node cannot use "
            "it until it signs in again", account)
    return None


def set_password(account: str, password: str, *, service: str = _SERVICE) -> str:
    """Persist a secret in the node's own file.

    Returns the backend used (``encrypted_file``). Raises
    ``keyring.errors.KeyringError`` when the file cannot be written, so
    callers that already handle a failed store keep working; the secret is
    then only in memory for this run.
    """
    try:
        _file_set(account, password)
    except (OSError, ValueError, InvalidToken) as file_exc:
        _set_backend("memory")
        msg = (f"Could not save credentials to {_STORE_PATH}: {file_exc}. "
               "Credentials are memory-only; a restart may mint a new node id.")
        _set_error(msg)
        logger.error("%s", msg)
        raise keyring.errors.KeyringError(msg) from file_exc
    _unreadable.discard(account)
    with _lock:
        _legacy_checked.add(account)
    _set_backend("encrypted_file")
    if not _read_denied:
        _set_error(None)
    return "encrypted_file"


def delete_password(account: str, *, service: str = _SERVICE) -> None:
    """Remove a secret from the file, and any legacy keychain copy (silently)."""
    try:
        _file_delete(account)
    except OSError as exc:
        logger.debug("Could not delete encrypted credential %s: %s", account, exc)
    if not _read_denied:
        _legacy_keychain_delete(account, service)
    with _lock:
        _legacy_checked.add(account)


def reset_for_tests() -> None:
    global _backend, _last_error, _read_denied
    _backend, _last_error, _read_denied = "encrypted_file", None, False
    _unreadable.clear()
    _legacy_checked.clear()


def read_problem() -> Optional[str]:
    """Plain words for why a saved credential could not be read, or None."""
    if not _read_denied:
        return None
    if API_KEY_ACCOUNT in _unreadable:
        return ("macOS keychain access was denied: an older version of the "
                "node saved its cloud credentials in the keychain, and macOS "
                "would not release them without a password dialog, which the "
                "node never shows. There is no other copy, so it is not "
                "signed in to the cloud. Link the node again from The "
                "Telescope Net app; it keeps its credentials in its own file "
                "from now on.")
    if _unreadable:
        # The API key was read, so the node is signed in; only an optional
        # credential (the recovery token) is missing.
        return ("macOS keychain access was denied for an old keychain copy; "
                "the node is signed in using its encrypted copy under data/, "
                "but it has no copy of its cloud recovery token, so it cannot "
                "recover on its own if its API key stops working. Link the "
                "node again from The Telescope Net app to replace it.")
    return ("macOS keychain access was denied for an old keychain copy; the "
            "node is using its encrypted copy under data/ instead.")


def status_snapshot() -> dict:
    """Fields suitable for CloudCommunicator.status / dashboard."""
    return {
        "credential_store_backend": _backend,
        "credential_store_error": _last_error,
        # True when a secret will survive restart.
        "credential_store_ok": _backend in ("keyring", "encrypted_file"),
        # Issue #257: keychain refused vs simply not signed in.
        "credential_store_read_denied": _read_denied,
        "credential_store_problem": read_problem(),
    }
