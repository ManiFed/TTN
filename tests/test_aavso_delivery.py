"""The path from a fresh install to AAVSO must not block or lose good data."""

from unittest import mock

import pytest

from cloud import data_pipeline
from src.aavso_submission import preflight, submit
from src.shared_models import is_exoplanet_name


def test_fresh_cloud_install_can_run_its_plan():
    """The shipped config has dry_run on and no observer code."""
    cfg = {"aavso": {"observer_code": "", "dry_run": True},
           "cloud": {"enabled": True}}
    pf = preflight(cfg, cloud_connected=True)
    assert pf["ok"] is True and pf["problems"] == []


def test_standalone_node_still_needs_its_own_settings():
    pf = preflight({"aavso": {"observer_code": "", "dry_run": True},
                    "cloud": {"enabled": False}})
    assert pf["problems"] == [
        "aavso.dry_run: true", "aavso.observer_code", "aavso.username/password"]


@pytest.mark.parametrize("name", ["WASP-77 A b", "TOI-1516 b", "HD 209458 b"])
def test_planet_names(name):
    assert is_exoplanet_name(name)


@pytest.mark.parametrize("name", ["T CrB", "SS Cyg", "Z Cam", "V404 Cyg", "b Per", ""])
def test_variable_star_names(name):
    assert not is_exoplanet_name(name)


def test_node_does_not_post_a_transit_as_a_variable_star():
    result = submit({"target_name": "WASP-33 b", "quality_flag": "good"},
                    {"aavso": {"observer_code": "EGBA"}})
    assert result["status"] == "skipped" and result["file_path"] is None


@pytest.mark.parametrize("status,accepted,alerts", [
    ("accepted", 3, False), ("dry_run", 0, False), ("accepted", 2, True),
    ("error", 0, True), ("rejected", 0, True), ("skipped", 0, True),
])
def test_operator_hears_about_undelivered_observations(status, accepted, alerts):
    with mock.patch.object(data_pipeline.ops_alerts, "send") as send:
        data_pipeline._alert_if_undelivered({}, status, accepted, 3, "why")
    assert send.called is alerts


def test_access_check_alerts_when_sign_in_fails(monkeypatch):
    from cloud import data_pipeline
    from src import aavso_webobs

    alerts = []
    monkeypatch.setattr(data_pipeline.ops_alerts, "send",
                        lambda text, config=None, **k: alerts.append(text))
    monkeypatch.setattr(data_pipeline.aavso_webobs, "check_access",
                        lambda cfg: aavso_webobs.Result("error", message="refused"))
    cfg = {"aavso": {"observer_code": "EGBA", "dry_run": False}}

    assert data_pipeline.check_aavso_access(cfg) == "error"
    assert alerts and "refused" in alerts[0]


def test_access_check_never_uploads():
    from src import aavso_webobs

    class Page:
        status_code, headers = 200, {}
        url = aavso_webobs.SUBMIT_URL
        text = ('<form method="post" enctype="multipart/form-data">'
                '<input type="file" name="f"></form>')

    class Session:
        def get(self, *a, **k):
            return Page()

        def post(self, *a, **k):
            raise AssertionError("the check must not post anything")

    assert aavso_webobs.check_access({}, session=Session()).status == "ready"
