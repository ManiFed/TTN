"""Plate-solve diagnostics (#207/#206), FITS listing (#199), site setting (#197)."""
import os
from types import SimpleNamespace

import pytest
import yaml

import src.dashboard as dashboard
import src.photometry as photometry
from src import astap_db


def _astap(monkeypatch, codes, output="No solution found!"):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=codes[len(calls) - 1], stdout=output, stderr="")

    monkeypatch.setattr(photometry.subprocess, "run", run)
    monkeypatch.setattr(photometry, "find_databases", lambda: (None, ["d50"]))
    monkeypatch.setattr(photometry, "_count_stars", lambda path: 90)
    return calls


def test_failure_retries_with_auto_fov_and_reports_context(monkeypatch):
    calls = _astap(monkeypatch, [1, 1, 1])
    result = photometry._run_astap("x.fits", 10, 20, "astap", 10, fov_deg=0.72)
    # Hinted solve, auto plate scale, then one blind whole-sky search (#262).
    assert [c[c.index("-fov") + 1] for c in calls] == ["0.7200", "0.0000", "0.7200"]
    assert [c[c.index("-r") + 1] for c in calls] == ["10", "10", "180"]
    for part in ("No solution found!", "stars=90", "db=D50", "-r 10", "-fov 0.720"):
        assert part in result.message


def test_retry_can_succeed_and_other_errors_are_not_retried(monkeypatch):
    _astap(monkeypatch, [1, 0])
    assert photometry._run_astap("x.fits", 10, 20, "astap", 10, fov_deg=0.72)
    calls = _astap(monkeypatch, [2], output="Access violation")
    result = photometry._run_astap("x.fits", 10, 20, "astap", 10, fov_deg=0.72)
    assert len(calls) == 1 and "access violation" in result.message


def test_database_detection_and_coverage(monkeypatch, tmp_path):
    (tmp_path / "d05_0101.1476").write_bytes(b"x")
    monkeypatch.setattr(astap_db.platform, "system", lambda: "Linux")
    monkeypatch.setitem(astap_db.CATALOG_DIRS, "Linux", [tmp_path])
    assert astap_db.find_databases() == (tmp_path, ["d05"])
    assert "install D80" in astap_db.coverage_warning(["d05"], 0.4)
    assert astap_db.coverage_warning(["d50"], 0.72) is None


def test_fits_list_is_newest_first_across_folders(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for rel, mtime in (("fits_export/2026-12-07/z_old.fits", 1000),
                       ("fits_export/2026-12-07/a_new.fits", 3000),
                       ("data/fits/other.fits", 2000)):
        os.makedirs(os.path.dirname(rel), exist_ok=True)
        with open(rel, "wb") as fh:
            fh.write(b"not a fits file")
        os.utime(rel, (mtime, mtime))
    files = dashboard.app.test_client().get("/api/fits/list?limit=2").get_json()["files"]
    assert [f["filename"] for f in files] == ["a_new.fits", "other.fits"]
    assert files[0]["header_error"] is True


@pytest.fixture
def site_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(yaml.dump(
        {"safety": {"observer": {"latitude": 31.742, "longitude": -99.3217}}}))
    monkeypatch.setattr(dashboard, "_tel", None)
    monkeypatch.setattr(dashboard, "_cloud", None)
    monkeypatch.setattr(dashboard, "_safety_mgr", None)
    return tmp_path / "config.yaml"


def test_set_site_persists_and_survives_cloud_push(site_config):
    client = dashboard.app.test_client()
    reply = client.post("/api/site", json={
        "latitude": 31.55, "longitude": -99.38, "elevation": 500}).get_json()
    assert reply["source"] == "manual" and reply["elevation"] == 500
    dashboard._on_cloud_location(31.742, -99.3217)
    saved = yaml.safe_load(site_config.read_text())
    assert saved["safety"]["observer"]["latitude"] == 31.55
    dashboard._on_cloud_location(40.0, -100.0, session=True)
    saved = yaml.safe_load(site_config.read_text())
    assert saved["safety"]["observer"]["latitude"] == 40.0


def test_set_site_rejects_missing_elevation(site_config):
    reply = dashboard.app.test_client().post(
        "/api/site", json={"latitude": 31.55, "longitude": -99.38})
    assert reply.status_code == 400


def test_session_site_is_what_every_reader_sees_then_manual_returns(site_config):
    client = dashboard.app.test_client()
    client.post("/api/site", json={
        "latitude": 31.55, "longitude": -99.38, "elevation": 500})
    dashboard._on_cloud_location(40.0, -100.0, session=True)
    assert dashboard._load_config()["safety"]["observer"]["latitude"] == 40.0
    assert dashboard._observer_lat_lon_from_disk()[0] == 40.0
    dashboard._on_cloud_location(31.742, -99.3217)  # session over
    assert dashboard._load_config()["safety"]["observer"]["latitude"] == 31.55
    assert dashboard._observer_lat_lon_from_disk()[0] == 31.55


def test_moving_the_site_flags_the_old_horizon_mask(site_config):
    cfg = yaml.safe_load(site_config.read_text())
    cfg["safety"]["horizon_mask"] = [[10, 0], [10, 120], [10, 240]]
    site_config.write_text(yaml.dump(cfg))
    client = dashboard.app.test_client()
    reply = client.post("/api/site", json={
        "latitude": 31.55, "longitude": -99.38, "elevation": 500}).get_json()
    assert reply["horizon_scan_needed"] is True
    client.post("/api/safety/horizon-mask", json={"polygon": []})
    assert client.get("/api/site").get_json()["horizon_scan_needed"] is False


def test_session_end_without_manual_site_returns_home_everywhere(site_config):
    dashboard._on_cloud_location(31.55, -99.38)
    dashboard._on_cloud_location(40.0, -100.0, session=True)
    dashboard._on_cloud_location(31.55, -99.38)
    assert dashboard._load_config()["safety"]["observer"]["latitude"] == 31.55
    assert dashboard._observer_lat_lon_from_disk()[0] == 31.55


@pytest.mark.parametrize("session_lat, updates", [(40.0, 0), (0, 1)])
def test_site_update_leaves_session_sky_brightness(monkeypatch, session_lat, updates):
    from cloud import registry
    statements = []
    monkeypatch.setattr(registry.db, "execute", lambda sql, args=(): statements.append(sql))
    monkeypatch.setattr(registry.db, "query_one",
                        lambda *a: {"portable": 1, "session_lat": session_lat})
    monkeypatch.setattr(registry, "fetch_light_pollution", lambda *a: (21.0, 3))
    assert registry.update_location(
        "n", {"latitude": 31.55, "longitude": -99.38, "elevation": 500})["ok"]
    assert sum("light_pollution_mpsas" in s for s in statements) == updates


def test_ending_a_session_does_not_wait_for_the_brightness_lookup(monkeypatch):
    import threading
    from cloud import registry
    release, stored = threading.Event(), threading.Event()
    monkeypatch.setattr(registry.db, "query_one",
                        lambda *a: {"portable": 1, "latitude": 31.5, "longitude": -99.3})
    monkeypatch.setattr(registry.db, "execute",
                        lambda sql, args=(): "bortle" in sql and stored.set())

    def slow_lookup(*args):
        release.wait(5)
        return 21.0, 3

    monkeypatch.setattr(registry, "fetch_light_pollution", slow_lookup)
    registry.end_session("n")
    assert not stored.is_set()
    release.set()
    assert stored.wait(5)


def test_brightness_is_only_saved_for_the_site_it_was_looked_up_for(monkeypatch):
    from cloud import registry
    writes = []
    monkeypatch.setattr(registry.db, "execute",
                        lambda sql, args=(): writes.append((sql, args)))
    monkeypatch.setattr(registry, "fetch_light_pollution", lambda *a: (21.0, 3))
    registry._store_sky_brightness("n", 31.5, -99.3, "")
    sql, args = writes[0]
    assert "latitude = %s AND longitude = %s" in sql
    assert args == (21.0, 3, "n", 31.5, -99.3)
