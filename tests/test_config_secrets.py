"""config.yaml secrets must not leave the node, and masks must not be saved."""

import pathlib
import unittest

import yaml

from src import dashboard
from src.config_secrets import redact_text
from telescope_mcp.redact import MASK
from tests.gauntlet.test_config_faults import TempCwdTestCase

CONFIG = """\
# node config
observatory:
  name: test
safety:
  enabled: true
aavso:
  username: observer1
  password: hunter2   # keep me
cloud:
  api_key: |
    key-abc
  token: ${CLOUD_TOKEN}
alpaca:
  default_server:
    address: 10.0.0.5
"""
SECRETS = ("observer1", "hunter2", "key-abc")


class ConfigSecretsTest(TempCwdTestCase):
    def setUp(self):
        super().setUp()
        dashboard._last_good_config = {}
        self.write("config.yaml", CONFIG)
        self.client = dashboard.app.test_client()

    def stored(self):
        return yaml.safe_load(pathlib.Path("config.yaml").read_text())

    def assert_secrets_kept(self):
        cfg = self.stored()
        self.assertEqual(cfg["aavso"]["username"], "observer1")
        self.assertEqual(cfg["aavso"]["password"], "hunter2")
        self.assertEqual(cfg["cloud"]["api_key"].strip(), "key-abc")

    def test_reads_are_masked(self):
        for url in ("/api/config", "/api/config/parsed"):
            body = self.client.get(url).get_data(as_text=True)
            for secret in SECRETS:
                self.assertNotIn(secret, body, url)
            self.assertIn(MASK, body)
            self.assertIn("${CLOUD_TOKEN}", body)
        text = redact_text(CONFIG)
        self.assertIn("# keep me", text)
        yaml.safe_load(text)

    def test_text_round_trip_keeps_secrets(self):
        text = self.client.get("/api/config").get_data(as_text=True)
        resp = self.client.post("/api/config", data=text, content_type="text/yaml")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assert_secrets_kept()

    def test_parsed_round_trip_keeps_secrets(self):
        data = self.client.get("/api/config/parsed").get_json()
        resp = self.client.post("/api/config/parsed", json=data)
        self.assertEqual(resp.status_code, 200)
        self.assert_secrets_kept()

    def test_json_patch_keeps_masked_and_accepts_new_values(self):
        self.client.post("/api/config", json={"aavso": {"password": MASK}})
        self.assert_secrets_kept()
        self.client.post("/api/config", json={"aavso": {"password": "new"}})
        self.assertEqual(self.stored()["aavso"]["password"], "new")

    def test_mask_with_nothing_stored_is_not_saved(self):
        self.client.post("/api/config", json={"other": {"token": MASK}})
        self.assertNotIn(MASK, pathlib.Path("config.yaml").read_text())

    def test_anchors_and_merge_keys_round_trip(self):
        head = "observatory:\n  name: t\nsafety: {}\ncloud: {}\nalpaca: {}\n"
        for body in (
            "aavso:\n  password: &pw hunter2\nother: *pw\n",
            "aavso:\n  password: &pw 987654\nother: *pw\n",
            "defaults: &d {username: observer1, password: hunter2}\n"
            "aavso:\n  <<: *d\n",
            "aavso:\n  <<: {username: observer1, password: hunter2}\n",
        ):
            with self.subTest(body=body):
                self.write("config.yaml", head + body)
                before = self.stored()
                text = self.client.get("/api/config").get_data(as_text=True)
                parsed = self.client.get("/api/config/parsed").get_data(as_text=True)
                for secret in ("observer1", "hunter2", "987654"):
                    self.assertNotIn(secret, text + parsed)
                resp = self.client.post(
                    "/api/config", data=text, content_type="text/yaml")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self.stored(), before)

    def test_shared_mapping_cannot_copy_a_secret_somewhere_readable(self):
        text = self.client.get("/api/config").get_data(as_text=True)
        head = text.split("aavso:")[0]
        rest = "cloud:" + text.split("cloud:")[1]
        body = (head + 'display: &a {username: "***set***"}\naavso: *a\n' + rest)
        self.client.post("/api/config", data=body, content_type="text/yaml")
        self.assertEqual(self.stored()["aavso"]["username"], "observer1")
        self.assertNotIn("username", self.stored()["display"])


if __name__ == "__main__":
    unittest.main()
