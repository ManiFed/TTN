"""The API image must contain every local package the cloud imports."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_copies_every_local_package_the_cloud_imports():
    """cloud/readiness.py imported alpaca, which the image never had, so
    every node incident report answered 500 in production."""
    local = {p.parent.name for p in ROOT.glob("*/__init__.py")}
    imported = set()
    for source in (ROOT / "cloud").rglob("*.py"):
        imported.update(re.findall(r"^\s*(?:from|import) (\w+)",
                                   source.read_text(encoding="utf-8"), re.M))
    copied = set(re.findall(r"^COPY (\w+)/ ",
                            (ROOT / "Dockerfile.cloud").read_text(), re.M))
    assert (imported & local) <= copied
