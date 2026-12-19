# -*- mode: python ; coding: utf-8 -*-
#
# The Telescope Net Node Agent — PyInstaller spec
#
# Build the one-file bundle:
#   pyinstaller build/node_agent.spec
#
# Output:  dist/TelescopeNetNode[.exe]
#
# Requirements:
#   pip install pyinstaller
#   (All runtime deps must be installed in the active venv)
#   build/binaries/astap        (macOS/Linux — placed by build.py download_astap)
#   build/binaries/astap.exe    (Windows)

import os
import sys
import glob as _glob
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent          # repo root (build/ is one level down)
ENTRY = ROOT / "src" / "main_service.py"

block_cipher = None

# ── Hidden imports ─────────────────────────────────────────────────────────────
# PyInstaller cannot detect dynamic imports. List everything used at runtime
# that static analysis misses.

hidden_imports = [
    # ── MCP tool interface (imported lazily behind --mcp, so static analysis
    #    never reaches it) ───────────────────────────────────────────────────
    "telescope_mcp",
    "telescope_mcp.local_server",
    "telescope_mcp.node_server",
    "telescope_mcp.register_client",
    "telescope_mcp.codex_config",
    "tomllib",
    "telescope_mcp.doctor",
    "telescope_mcp.client",
    "telescope_mcp.guard",
    "telescope_mcp.redact",
    "telescope_mcp.tools",
    "telescope_mcp.tools.hardware",
    "telescope_mcp.tools.images",
    "telescope_mcp.tools.member",
    "telescope_mcp.tools.network",
    "telescope_mcp.tools.integrity",
    "telescope_mcp.tools.tonight",
    "telescope_mcp.tools.admin",
    "telescope_mcp.tools.setup",
    "telescope_mcp.guest_link",
    "telescope_mcp.session_store",
    "src.setup_assistant",
    "mcp",
    "mcp.server",
    "mcp.server.mcpserver",
    "mcp.server.stdio",

    # ── astropy ────────────────────────────────────────────────────────────────
    "astropy",
    "astropy.io.fits",
    "astropy.io.fits.hdu",
    "astropy.io.fits.hdu.image",
    "astropy.io.fits.hdu.hdulist",
    "astropy.io.fits.hdu.table",
    "astropy.wcs",
    "astropy.wcs.wcs",
    "astropy.wcs.utils",
    "astropy.coordinates",
    "astropy.coordinates.sky_coordinate",
    "astropy.coordinates.angles",
    "astropy.coordinates.builtin_frames",
    "astropy.time",
    "astropy.time.core",
    "astropy.units",
    "astropy.units.si",
    "astropy.units.equivalencies",
    "astropy.table",
    "astropy.table.table",
    "astropy.stats",
    "astropy.stats.sigma_clipping",
    "astropy.visualization",
    "astropy.utils",
    "astropy.utils.data",
    "astropy.config",

    # ── photutils ─────────────────────────────────────────────────────────────
    "photutils",
    "photutils.aperture",
    "photutils.aperture.circle",
    "photutils.aperture.core",
    "photutils.aperture.photometry",
    "photutils.detection",
    "photutils.detection.daofinder",
    "photutils.centroids",
    "photutils.centroids.core",
    "photutils.centroids.gaussian",
    "photutils.background",
    "photutils.background.core",
    "photutils.psf",
    # Needed by CircularAperture → photutils.geometry (PyInstaller miss; issue #78)
    "photutils.geometry",
    "photutils.geometry.core",
    "photutils.utils",

    # ── astroquery ────────────────────────────────────────────────────────────
    "astroquery",
    "astroquery.gaia",
    "astroquery.gaia.core",
    "astroquery.vizier",
    "astroquery.vizier.core",
    "astroquery.utils",
    "astroquery.utils.tap",
    "astroquery.utils.tap.core",
    "astroquery.query",

    # ── scipy (pulled by astropy / photutils) ─────────────────────────────────
    "scipy",
    "scipy.ndimage",
    "scipy.ndimage.filters",
    "scipy.ndimage.morphology",
    "scipy.optimize",
    "scipy.optimize.minpack",
    "scipy.signal",
    "scipy.stats",
    "scipy.stats.stats",
    "scipy.linalg",
    "scipy.interpolate",
    "scipy.special",

    # ── numpy ─────────────────────────────────────────────────────────────────
    "numpy.lib.format",
    "numpy.lib.stride_tricks",
    "numpy.core._methods",
    "numpy.fft",
    "numpy.random",

    # ── Flask / Werkzeug / Jinja2 ─────────────────────────────────────────────
    "flask",
    "flask.templating",
    "flask.json",
    "werkzeug",
    "werkzeug.serving",
    "werkzeug.debug",
    "werkzeug.exceptions",
    "werkzeug.routing",
    "jinja2",
    "jinja2.ext",
    "click",

    # ── PIL / Pillow ───────────────────────────────────────────────────────────
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageFilter",
    "PIL.ImageOps",
    "PIL.PngImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.TiffImagePlugin",
    "PIL.IcnsImagePlugin",

    # ── requests stack ────────────────────────────────────────────────────────
    "requests",
    "requests.adapters",
    "requests.auth",
    "urllib3",
    "urllib3.util",
    "urllib3.util.retry",
    "certifi",
    "charset_normalizer",
    "idna",

    # ── PyYAML ────────────────────────────────────────────────────────────────
    "yaml",
    "yaml.representer",
    "yaml.constructor",

    # ── pyongc ────────────────────────────────────────────────────────────────
    "pyongc",
    "pyongc.ongc",

    # ── alpaca package ────────────────────────────────────────────────────────
    "alpaca",
    "alpaca.telescope",
    "alpaca.camera",
    "alpaca.focuser",
    "alpaca.autofocus",
    "alpaca.filterwheel",
    "alpaca.platesolve",
    "alpaca.safety_manager",
    "alpaca.device_manager",
    "alpaca.discovery",
    "alpaca.covercalibrator",
    "alpaca.client",

    # ── src package ───────────────────────────────────────────────────────────
    "src",
    "src.dashboard",
    "src.shared_models",
    "src.photometry",
    "src.science_preload",
    "src.stacking",
    "src.image_watcher",
    "src.cloud_communicator",
    "src.aavso_submission",
    "src.fits_export",
    "src.geolocation",
    "src.sleep_prevention",
    # Imported lazily (doctor, installer paths); listed so a frozen build
    # can always find where it is installed and its credential store.
    "src.install_location",
    "src.credential_store",
    "src.self_update",

    # ── standard library modules PyInstaller sometimes misses ─────────────────
    "logging.handlers",
    "email.mime.text",
    "email.mime.multipart",
    "email.mime.application",
    "http.server",
    "http.client",
    "xml.etree.ElementTree",
    "xml.etree.cElementTree",
    "html.parser",
    "urllib.request",
    "urllib.parse",
    "urllib.error",
    "ssl",
    "socket",
    "threading",
    "multiprocessing",
    "concurrent.futures",
    "hashlib",
    "hmac",
    "base64",
    "gzip",
    "zipfile",
    "tarfile",
    "tempfile",
]

# Sweep remaining photutils submodules so the next Cython/submodule gap does not
# hard-block aperture photometry again (hardening on top of #82 / issue #78).
# Fail the freeze build if collection itself errors (Codex P2) — do not silently
# ship with only the explicit list.
hidden_imports += collect_submodules("photutils", on_error="raise")

# ── Data files ─────────────────────────────────────────────────────────────────
# Tuples: (source_path, dest_directory_in_bundle)

# Find the pyongc database wherever it's installed in the active environment.
# Using importlib avoids hardcoding the venv path.
try:
    import pyongc as _pyongc
    _pyongc_db = str(Path(_pyongc.__file__).parent / "ongc.db")
    _pyongc_datas = [(_pyongc_db, "pyongc")]
except Exception:
    _pyongc_datas = []

# Find the astropy IERS data tables (needed for accurate time conversions)
try:
    import astropy.utils.iers as _iers
    _iers_dir = str(Path(_iers.__file__).parent / "data")
    _iers_datas = [(_iers_dir, "astropy/utils/iers/data")]
except Exception:
    _iers_datas = []

# Find the certifi CA bundle
try:
    import certifi as _certifi
    _certifi_datas = [(str(Path(_certifi.__file__).parent / "cacert.pem"), "certifi")]
except Exception:
    _certifi_datas = []

# astroquery ships non-.py package data (CITATION files, per-service test/
# config data) that PyInstaller's import-based analysis never sees, since
# it's not reached via any `import`. Every comparison-star lookup through
# astroquery (APASS, Gaia) crashed at runtime with a missing
# ".../astroquery/CITATION" file until this was added -- silently turning
# into "no comparison stars found" for every single frame in the bundled
# app, though it worked fine when run from source (where the package data
# just lives on disk next to the code).
try:
    _astroquery_datas = collect_data_files("astroquery")
except Exception:
    _astroquery_datas = []

# photutils reads its own dist-info at runtime (importlib.metadata.version(),
# and photutils.utils._optional_deps' importlib.metadata.requires() call),
# which PyInstaller's import analysis doesn't pick up since it's not a normal
# import — without this, the frozen app crashes on the first stacked frame
# with "No package metadata was found for photutils".
try:
    _photutils_metadata = copy_metadata("photutils")
except Exception:
    _photutils_metadata = []

# photutils.psf and photutils.background check scipy's version through its
# dist-info; without it both fail to import in the bundle.
_scipy_metadata = copy_metadata("scipy")

# pyvo (imported by astroquery.vizier) opens data files at import time. When
# they are missing astropy tries to download them, gets a 404, and the Vizier
# comparison-star lookup cannot be imported at all.
_pyvo_datas = collect_data_files("pyvo")

# D05 star catalog (macOS only) — build.py downloads and expands ASTAP's own
# D05 .pkg into build/binaries/astap_db_d05/ before this spec runs (see
# download_default_star_catalog()). Bundling it lets connect_my_telescope
# (telescope_mcp/tools/star_catalog.py) copy it into ASTAP's system database
# path on first connect with no network access needed — D20/D50/D80 stay
# runtime-only downloads since they're too large to bundle. PyInstaller's
# `datas` wants individual files, not a directory, so this walks the tree.
_astap_db_d05 = ROOT / "build" / "binaries" / "astap_db_d05"
_astap_db_datas = []
if _astap_db_d05.is_dir():
    for _f in _astap_db_d05.rglob("*"):
        if _f.is_file():
            _rel_dir = _f.parent.relative_to(_astap_db_d05)
            _astap_db_datas.append((str(_f), str(Path("astap_db_d05") / _rel_dir)))
else:
    print(
        f"\nNOTE: No bundled D05 star catalog at {_astap_db_d05}\n"
        "  Run: python build/build.py --download-star-catalog\n"
        "  connect_my_telescope will fall back to a runtime download.\n"
    )

datas = (
    # Config template — installer writes the real config; this is the fallback
    [(str(ROOT / "build" / "config.template.yaml"), ".")]

    + _pyongc_datas
    + _iers_datas
    + _certifi_datas
    + _astroquery_datas
    + _photutils_metadata
    + _scipy_metadata
    + _pyvo_datas
    + _astap_db_datas
    + [(str(ROOT / "src" / "setup_ui" / "index.html"), "src/setup_ui")]
)

# ── ASTAP binary ──────────────────────────────────────────────────────────────
# build.py downloads the correct binary to build/binaries/ before running
# PyInstaller. Bundle it alongside the main executable so the node agent can
# call it without any separate installation.

_binaries = []
_astap_bin = ROOT / "build" / "binaries" / ("astap.exe" if sys.platform == "win32" else "astap")
if _astap_bin.exists():
    _binaries.append((str(_astap_bin), "."))
elif os.environ.get("ALLOW_NO_ASTAP") == "1":
    print(
        f"\nWARNING: ASTAP binary not found at {_astap_bin}\n"
        "  Bundle will fall back to pointing-WCS (less accurate).\n"
    )
else:
    # A bundle without ASTAP ships a node whose plate_solver commissioning
    # check can never pass, and members cannot fix that themselves.
    raise SystemExit(
        f"ASTAP binary not found at {_astap_bin}\n"
        "  Run: python build/build.py --download-astap\n"
        "  (or set ALLOW_NO_ASTAP=1 for a deliberate dev build)"
    )

# ── Analysis ───────────────────────────────────────────────────────────────────

a = Analysis(
    [str(ENTRY)],
    pathex=[str(ROOT), str(ROOT / "src")],
    binaries=_binaries,
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    # pin_pyz_hook first: it must hold the executable open before anything
    # else gets a chance to import lazily (issue #349).
    runtime_hooks=[str(ROOT / "build" / "pin_pyz_hook.py"),
                   str(ROOT / "build" / "runtime_hook.py")],
    excludes=[
        # Exclude heavy packages we don't use
        "tkinter",
        "matplotlib",
        "IPython",
        "jupyter",
        "notebook",
        "pandas",
        "sympy",
        "test",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# ── One-file exe ───────────────────────────────────────────────────────────────

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="TelescopeNetNode",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX rewrites Mach-O binaries, which invalidates code signatures.
    upx=sys.platform != "darwin",
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,          # Keep console for log output; Windows Service wrapper hides it
    disable_windowed_traceback=False,
    target_arch=None,
    # macOS Developer ID signing (hardened runtime + notarization). PyInstaller
    # signs every embedded dylib/binary with this identity before packing them.
    # Unset locally and in unsigned builds.
    codesign_identity=os.environ.get("CODESIGN_IDENTITY") or None,
    entitlements_file=str(ROOT / "build" / "macos" / "entitlements.plist")
    if os.environ.get("CODESIGN_IDENTITY") else None,
    icon=str(ROOT / "build" / "icon.ico") if (ROOT / "build" / "icon.ico").exists() else None,
)
