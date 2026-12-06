"""
PyInstaller runtime hook — executed before any app code in the frozen bundle.

Adds the bundle's extraction directory (sys._MEIPASS) to PATH so the bundled
ASTAP binary can be found by subprocess.run(["astap", ...]) without an
absolute path in config.yaml.
"""
import os
import sys

def _pin_ca_bundle():
    """Point TLS at a CA bundle that outlives the extraction directory.

    A one-file bundle unpacks to a temp dir (_MEIxxxx). macOS periodically
    cleans /var/folders while the app is still running, after which
    certifi's bundled cacert.pem is gone and every cloud call fails with
    "Could not find a suitable TLS CA certificate bundle". Copy the bundle to
    a stable per-user path once, and fall back to the system store.
    """
    import shutil
    from pathlib import Path

    # An operator-set bundle always wins, even if we cannot verify it here.
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE"):
        return
    stable = Path.home() / ".ttn" / "cacert.pem"
    src = Path(getattr(sys, "_MEIPASS", "")) / "certifi" / "cacert.pem"
    try:
        if src.is_file() and (not stable.is_file() or stable.stat().st_size != src.stat().st_size):
            stable.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, stable)
    except OSError:
        pass
    for candidate in (stable, Path("/etc/ssl/cert.pem")):
        if candidate.is_file():
            os.environ["REQUESTS_CA_BUNDLE"] = str(candidate)
            os.environ["SSL_CERT_FILE"] = str(candidate)
            return



if hasattr(sys, "_MEIPASS"):
    _bundle_dir = sys._MEIPASS
    _path = os.environ.get("PATH", "")
    if _bundle_dir not in _path:
        os.environ["PATH"] = _bundle_dir + os.pathsep + _path

    # Prefer a CA bundle that outlives the extraction dir (see above), then fall
    # back to the bundled certifi CA (issue #80: frozen macOS builds hit
    # CERTIFICATE_VERIFY_FAILED on Gaia/Vizier without one).
    _pin_ca_bundle()
    _cacert = os.path.join(_bundle_dir, "certifi", "cacert.pem")
    if os.path.isfile(_cacert):
        os.environ.setdefault("SSL_CERT_FILE", _cacert)
        os.environ.setdefault("REQUESTS_CA_BUNDLE", _cacert)
