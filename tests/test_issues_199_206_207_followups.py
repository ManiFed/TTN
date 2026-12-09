"""Residual checks for #199, #206 and #207.

#231 did the main work; these pin the parts an operator still had no way to
see or trust:

  #199  every FITS source is listed, so a new frame cannot hide.
  #206  a stuck solve names the solver binary, so a GUI build is identifiable.
  #207  the status tool reports the database found and whether it covers the
        field, and a non-database file no longer counts as an installed one.
"""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import build.build as build
import src.photometry as photometry
import telescope_mcp.tools.star_catalog as star_catalog
from src import astap_db


@pytest.fixture
def linux_catalog(monkeypatch, tmp_path):
    """Point ASTAP's database lookup at an empty scratch directory."""
    monkeypatch.setattr(astap_db.platform, "system", lambda: "Linux")
    monkeypatch.setitem(astap_db.CATALOG_DIRS, "Linux", [tmp_path])
    return tmp_path


def test_a_non_database_file_is_not_an_installed_catalog(linux_catalog):
    # ASTAP's own program files live beside the databases, so "the folder is
    # not empty" used to report a catalog that was never installed (#207).
    (linux_catalog / "astap.ini").write_text("[astap]\n")
    assert astap_db.has_databases() is False
    assert star_catalog.catalog_installed() is False


def test_a_database_file_counts_whatever_its_suffix(linux_catalog):
    (linux_catalog / "d50_0101.1476").write_bytes(b"x")
    assert star_catalog.catalog_installed() is True
    (linux_catalog / "d50_0101.1476").unlink()
    (linux_catalog / "d80_0101.290").write_bytes(b"x")
    assert star_catalog.catalog_installed() is True


def test_an_installer_or_backup_folder_is_not_an_installed_catalog(
        linux_catalog):
    # Only a numbered database file counts. A downloaded installer that was
    # never run, or a folder of older databases, leaves no usable catalog.
    (linux_catalog / "d50_star_database.pkg").write_bytes(b"x")
    (linux_catalog / "d05_backup").mkdir()
    assert astap_db.has_databases() is False
    assert star_catalog.catalog_installed() is False


def test_status_and_setup_agree_on_an_unlisted_suffix(linux_catalog):
    # find_databases() used to accept only .1476/.290/.001 while the setup
    # check accepted any suffix, so the two disagreed about the same file.
    (linux_catalog / "d20_0101.999").write_bytes(b"x")
    assert star_catalog.catalog_installed() is True
    status = _status()
    assert status["installed"] is True
    assert status["databases"] == ["D20"]
    assert status["directory"] == str(linux_catalog)


def test_status_reports_the_family_and_warns_when_the_field_is_too_small(
        linux_catalog):
    (linux_catalog / "d05_0101.1476").write_bytes(b"x")
    status = _status(fov_deg=0.4)
    assert status["installed"] is True
    assert status["databases"] == ["D05"]
    assert status["min_field_deg"] == {"D05": 0.6}
    assert "install D80" in status["warning"]


def test_status_is_quiet_when_the_database_covers_the_field(linux_catalog):
    (linux_catalog / "d50_0101.1476").write_bytes(b"x")
    status = _status(fov_deg=0.72)
    assert status["databases"] == ["D50"]
    assert "warning" not in status


def _status(**kwargs):
    """Call the registered star_catalog_status tool with these arguments."""
    registered = {}

    class _Server:
        def tool(self):
            def wrap(fn):
                registered[fn.__name__] = fn
                return fn
            return wrap

    star_catalog.register(_Server())
    return registered["star_catalog_status"](**kwargs)


def test_a_timed_out_solve_names_the_solver_binary(monkeypatch):
    monkeypatch.setattr(photometry, "find_databases", lambda: (None, ["d50"]))
    monkeypatch.setattr(photometry, "_count_stars", lambda path: 90)

    def timeout(cmd, **kwargs):
        raise photometry.subprocess.TimeoutExpired(cmd, 90)

    monkeypatch.setattr(photometry.subprocess, "run", timeout)
    result = photometry._run_astap("x.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert not result.ok
    for part in ("timed out after 90 s", "solver:", "astap", "stars=90",
                 "db=D50", "-r 10", "-fov 0.720"):
        assert part in result.message


def test_macos_bundles_the_command_line_solver_not_the_gui_zip():
    # The GUI build opens an error dialog and waits for input when a solve
    # fails, which is what made the Mac node look hung (#206).
    for key in ("darwin_arm64", "darwin_x86_64"):
        url = build._ASTAP_RELEASES[key]
        assert "astap_command-line_version_macOS" in url
        assert "astap_mac" not in url


@pytest.mark.parametrize("where", ["fits_export", "data/fits", "watcher"])
def test_a_new_frame_is_listed_wherever_it_lands(monkeypatch, tmp_path, where):
    import src.dashboard as dashboard

    monkeypatch.chdir(tmp_path)
    watch = tmp_path / "watch"
    watch.mkdir()
    monkeypatch.setattr(dashboard, "_fits_header_info", lambda path, stat: ("", ""))
    monkeypatch.setitem(dashboard._state["image_watcher"], "watch_path", str(watch))
    target = {
        "fits_export": tmp_path / "fits_export" / "2026-12-07" / "img_1869.fits",
        "data/fits": tmp_path / "data" / "fits" / "img_1869.fits",
        "watcher": watch / "sub" / "img_1869.fits",
    }[where]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"not a real fits")

    listed = dashboard.app.test_client().get("/api/fits/list?limit=5").get_json()
    assert [f["filename"] for f in listed["files"]] == ["img_1869.fits"]
    assert listed["count"] == 1
