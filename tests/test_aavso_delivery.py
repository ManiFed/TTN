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
