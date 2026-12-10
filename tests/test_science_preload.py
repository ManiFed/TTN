"""Issue #238: science imports must not happen for the first time on a thread."""

import ast
import os
import pathlib
import subprocess
import sys

from src import science_preload

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGES = ("astropy", "photutils", "scipy", "astroquery")


def _covered(name: str) -> bool:
    return any(m == name or m.startswith(name + ".") for m in science_preload.MODULES)


def test_every_science_import_in_the_node_is_preloaded():
    missing = set()
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            missing.update(
                n for n in names
                if n.split(".")[0] in PACKAGES
                and n != "astroquery.gaia" and not _covered(n))
    assert not missing, f"add to science_preload.MODULES: {sorted(missing)}"


def test_importing_the_dashboard_loads_them_all(tmp_path):
    code = (
        "import sys, src.dashboard, src.science_preload as p\n"
        "missing = [m for m in p.MODULES if m not in sys.modules]\n"
        "sys.exit(repr(missing) if missing else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "HOME": str(tmp_path)}, timeout=300)
    assert result.returncode == 0, result.stderr[-2000:]
