"""Issue #198: /api/fits/list must be bounded and filterable."""
import os

import src.dashboard as dash


def _make(tmp_path):
    for d in ("2026-12-05", "2026-12-06", "2026-12-07"):
        os.makedirs(tmp_path / d)
        for i in range(3):
            (tmp_path / d / f"f{i}.fits").write_bytes(b"not a fits file")
    return str(tmp_path)


def _client(monkeypatch, export_dir):
    monkeypatch.setattr(
        dash, "_load_config",
        lambda: {"photometry": {"fits_export": {"export_dir": export_dir}}},
    )
    return dash.app.test_client()


def test_limit_newest_first(tmp_path, monkeypatch):
    c = _client(monkeypatch, _make(tmp_path))
    data = c.get("/api/fits/list?limit=4").get_json()
    assert data["count"] == 4 and data["truncated"] is True
    assert data["files"][0]["date"] == "2026-12-07"


def test_date_filter(tmp_path, monkeypatch):
    c = _client(monkeypatch, _make(tmp_path))
    data = c.get("/api/fits/list?date=2026-12-05").get_json()
    assert {f["date"] for f in data["files"]} == {"2026-12-05"}
    assert data["truncated"] is False


def test_bad_limit(tmp_path, monkeypatch):
    c = _client(monkeypatch, _make(tmp_path))
    assert c.get("/api/fits/list?limit=-1").status_code == 400
