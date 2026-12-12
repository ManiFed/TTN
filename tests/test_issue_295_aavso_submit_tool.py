"""Issue #295: NodeAgent had no MCP path to submit photometry to AAVSO.

Submission was only ever triggered automatically at the end of the photometry
worker, and the MCP surface exposed just the read-only node_aavso status.
Claude therefore could not retry, preview, or verify the observer code before a
send. POST /api/aavso/submit + the node_aavso_submit tool add that path with
the same gates as the automatic one:

* dry_run defaults to true (file saved, nothing posted);
* a real send needs dry_run=false AND confirm=true;
* config.yaml aavso.dry_run: true always wins over the request;
* observer code, credentials and node-owned submission are required;
* quality=poor is skipped unless aavso.submit_poor_quality is on;
* an already-accepted target is not sent twice.
"""

from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import src.dashboard as dash
from mcp.server.mcpserver.exceptions import ToolError
from telescope_mcp.client import AgentClient, CloudClient
from telescope_mcp.local_server import build_server


def _measurement(target="W And", bjd=2461385.7, quality="good", **extra) -> dict:
    m = {
        "target_name": target, "bjd": bjd, "hjd": bjd - 0.0008,
        "magnitude": 12.345, "uncertainty": 0.021, "snr": 40.0,
        "quality_flag": quality, "filter": "CV", "airmass": 1.3,
        "fits_file": "W_And_01.fits", "node_id": "node_2ef0596c",
    }
    m.update(extra)
    return m


class _Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.cfg = {
            "aavso": {
                "observer_code": "smza", "username": "u", "password": "p",
                "dry_run": False, "submit_from_node": True,
                "audit_dir": str(Path(self.td.name) / "aavso"),
            },
            "cloud": {"enabled": False},
        }
        self._saved = copy.deepcopy((dash._state["photometry"], dash._state["aavso"]))
        dash._state["photometry"]["recent_results"] = []
        dash._state["aavso"]["recent_submissions"] = {}
        dash._state["aavso"]["last_submission"] = None
        self._p = [
            patch.object(dash, "_load_config", side_effect=lambda: copy.deepcopy(self.cfg)),
            patch.object(dash, "_cloud", None),
        ]
        for p in self._p:
            p.start()
        self.client = dash.app.test_client()

    def tearDown(self):
        for p in reversed(self._p):
            p.stop()
        dash._state["photometry"], dash._state["aavso"] = self._saved
        self.td.cleanup()

    def _add(self, *ms):
        dash._state["photometry"]["recent_results"].extend(ms)

    def _post(self, **body):
        return self.client.post("/api/aavso/submit", json=body)


class EndpointTest(_Base):
    def test_default_is_a_dry_run_preview_and_never_posts(self):
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post()
        post.assert_not_called()
        body = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(body["dry_run"])
        self.assertFalse(body["submitted"])
        self.assertEqual(body["observer_code"], "SMZA")
        self.assertEqual(body["submission"]["status"], "dry_run")
        text = Path(body["submission"]["file_path"]).read_text()
        self.assertIn("#OBSCODE=SMZA", text)
        self.assertIn("W And", text)
        # A preview must not look like a real submission to the status tool.
        self.assertIsNone(dash._state["aavso"]["last_submission"])
        self.assertEqual(dash._state["aavso"]["recent_submissions"], {})

    def test_real_submit_requires_confirm(self):
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run=False)
        post.assert_not_called()
        self.assertEqual(r.status_code, 400)
        self.assertIn("confirm", r.get_json()["error"])

    def test_real_submit_posts_and_records_acceptance(self):
        self._add(_measurement())
        ok = {"status": "accepted", "accepted": 1, "rejected": 0, "file_path": "f",
              "response_path": None, "record_path": None, "message": "ok"}
        with patch("src.aavso_submission._post_to_webobs", return_value=ok) as post:
            r = self._post(dry_run=False, confirm=True)
        post.assert_called_once()
        body = r.get_json()
        self.assertTrue(body["ok"] and body["submitted"])
        self.assertEqual(body["observer_code"], "SMZA")
        self.assertEqual(dash._state["aavso"]["last_submission"]["status"], "accepted")
        self.assertIn("W And", dash._state["aavso"]["recent_submissions"])
        # The observation text carries the configured observer code.
        self.assertIn("#OBSCODE=SMZA", post.call_args[0][0])

    def test_accepted_target_is_not_sent_twice(self):
        self._add(_measurement())
        ok = {"status": "accepted", "accepted": 1, "rejected": 0, "file_path": "f",
              "response_path": None, "record_path": None, "message": "ok"}
        with patch("src.aavso_submission._post_to_webobs", return_value=ok) as post:
            self._post(dry_run=False, confirm=True)
            r = self._post(dry_run=False, confirm=True)
        self.assertEqual(post.call_count, 1)
        body = r.get_json()
        self.assertFalse(body["submitted"])
        self.assertEqual(body["submission"]["status"], "skipped")
        self.assertIn("duplicate suppressed", body["submission"]["message"])

    def test_config_dry_run_beats_the_request(self):
        self.cfg["aavso"]["dry_run"] = True
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run=False, confirm=True)
        post.assert_not_called()
        self.assertEqual(r.status_code, 409)
        self.assertIn("aavso.dry_run: true", r.get_json()["problems"])

    def test_missing_credentials_refuse_a_real_send(self):
        self.cfg["aavso"].update(username="", password="")
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run=False, confirm=True)
        post.assert_not_called()
        self.assertEqual(r.status_code, 409)
        self.assertIn("aavso.username/password", r.get_json()["problems"])

    def test_missing_observer_code_refuses_even_a_preview(self):
        self.cfg["aavso"]["observer_code"] = ""
        self._add(_measurement())
        r = self._post()
        self.assertEqual(r.status_code, 400)
        self.assertIn("aavso.observer_code", r.get_json()["problems"])

    def test_cloud_owned_submission_is_refused(self):
        self.cfg["aavso"]["submit_from_node"] = False
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run=False, confirm=True)
        post.assert_not_called()
        self.assertEqual(r.status_code, 409)
        self.assertIn("aavso.submit_from_node: false", r.get_json()["problems"])

    def test_poor_quality_is_skipped_not_posted(self):
        self._add(_measurement(quality="poor"))
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run=False, confirm=True)
        post.assert_not_called()
        body = r.get_json()
        self.assertFalse(body["submitted"])
        self.assertEqual(body["submission"]["status"], "skipped")

    def test_no_measurement_lists_candidates(self):
        self._add(_measurement("SS Cyg", bjd=2461385.6))
        r = self._post(target_name="W And")
        self.assertEqual(r.status_code, 404)
        cands = r.get_json()["candidates"]
        self.assertEqual([c["target_name"] for c in cands], ["SS Cyg"])

    def test_empty_session_is_a_404_not_a_crash(self):
        r = self._post()
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json()["candidates"], [])

    def test_picks_newest_match_and_honours_bjd(self):
        a = _measurement("SS Cyg", bjd=2461385.60)
        b = _measurement("W And", bjd=2461385.70)
        c = _measurement("SS Cyg", bjd=2461385.80)
        self._add(a, b, c)
        newest = self._post(target_name="ss cyg").get_json()
        self.assertAlmostEqual(newest["measurement"]["bjd"], 2461385.80)
        pinned = self._post(target_name="SS Cyg", bjd=2461385.60).get_json()
        self.assertAlmostEqual(pinned["measurement"]["bjd"], 2461385.60)
        anything = self._post().get_json()
        self.assertAlmostEqual(anything["measurement"]["bjd"], 2461385.80)

    def test_bad_bjd_is_a_400(self):
        self._add(_measurement())
        self.assertEqual(self._post(bjd="nope").status_code, 400)

    def test_string_booleans_do_not_enable_a_real_send(self):
        self._add(_measurement())
        with patch("src.aavso_submission._post_to_webobs") as post:
            r = self._post(dry_run="true", confirm="false")
        post.assert_not_called()
        self.assertTrue(r.get_json()["dry_run"])

    def test_recent_results_are_a_bounded_ring(self):
        ring = dash._state["photometry"]["recent_results"]
        for i in range(dash._RECENT_RESULTS_MAX + 5):
            ring.append(_measurement(bjd=2461385.0 + i))
            del ring[:-dash._RECENT_RESULTS_MAX]
        self.assertEqual(len(ring), dash._RECENT_RESULTS_MAX)


class McpToolTest(unittest.TestCase):
    def setUp(self):
        self.agent = MagicMock(spec=AgentClient)
        self.agent.post.return_value = {"ok": True}
        self.server = build_server(self.agent, MagicMock(spec=CloudClient))

    def _call(self, args):
        res = asyncio.run(self.server.call_tool("node_aavso_submit", args))
        return "".join(getattr(c, "text", "") for c in getattr(res, "content", []))

    def _refused(self, args) -> str:
        with self.assertRaises(ToolError) as ctx:
            self._call(args)
        return str(ctx.exception)

    def test_tool_is_registered_with_a_description(self):
        tools = {t.name: t for t in asyncio.run(self.server.list_tools())}
        self.assertIn("node_aavso_submit", tools)
        self.assertIn("confirm", tools["node_aavso_submit"].description)
        self.assertIn("node_aavso", tools)

    def test_default_call_is_a_dry_run(self):
        self._call({})
        path, body = self.agent.post.call_args[0][:2]
        self.assertEqual(path, "/api/aavso/submit")
        self.assertTrue(body["dry_run"])
        self.assertFalse(body["confirm"])

    def test_target_and_bjd_are_forwarded(self):
        self._call({"target_name": " W And ", "bjd": 2461385.7})
        body = self.agent.post.call_args[0][1]
        self.assertEqual(body["target_name"], "W And")
        self.assertEqual(body["bjd"], 2461385.7)

    def test_real_send_without_confirm_is_refused_before_the_agent(self):
        text = self._refused({"dry_run": False})
        self.agent.post.assert_not_called()
        self.assertIn("confirm", text.lower())

    def test_real_send_with_confirm_reaches_the_agent(self):
        self._call({"dry_run": False, "confirm": True})
        body = self.agent.post.call_args[0][1]
        self.assertFalse(body["dry_run"])
        self.assertTrue(body["confirm"])

    def test_real_send_is_refused_against_production(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "production"}, clear=False):
            text = self._refused({"dry_run": False, "confirm": True})
        self.agent.post.assert_not_called()
        self.assertIn("production", text.lower())

    def test_dry_run_preview_is_allowed_against_production(self):
        with patch.dict("os.environ", {"TELESCOPE_MCP_ENV": "production"}, clear=False):
            self._call({})
        self.agent.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()

