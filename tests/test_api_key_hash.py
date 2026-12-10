"""API-key hashing: new keys are stored as scrypt rows, old plaintext rows keep
working until they rewrite themselves, and retired ``sha256$`` rows are
rejected."""

import unittest
from unittest import mock

from cloud import registry

# A row in the retired format, for the key "secret-key". Written out so that no
# code here hashes a key the weak way.
RETIRED_ROW = ("sha256$"
               "85dbe15d75ef9308c7ae0f33c7a324cc"
               "6f4bf519a2ed2f3027bd33c140a4f9aa")


class ApiKeyHashTest(unittest.TestCase):
    def test_new_hash_is_scrypt_format_and_verifies(self):
        h = registry._hash_api_key("k" * 43)
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(registry._verify_api_key("k" * 43, h))
        self.assertFalse(registry._verify_api_key("x" * 43, h))
        self.assertFalse(registry._verify_api_key("", h))

    def test_same_key_hashes_differently(self):
        # Salted: two rows for one key must not share a digest.
        self.assertNotEqual(registry._hash_api_key("k" * 43),
                            registry._hash_api_key("k" * 43))

    def _auth(self, stored, presented):
        row = {"node_id": "n1", "api_key": stored}
        with mock.patch.object(registry.db, "query_one", return_value=row), \
             mock.patch.object(registry.db, "execute") as ex:
            return registry.authenticate("n1", presented), ex

    def test_stored_row_authenticates_without_rewrite(self):
        node, ex = self._auth(registry._hash_api_key("secret-key"), "secret-key")
        self.assertIsNotNone(node)
        ex.assert_not_called()

    def test_retired_sha256_row_rejects_its_key(self):
        node, ex = self._auth(RETIRED_ROW, "secret-key")
        self.assertIsNone(node)
        ex.assert_not_called()

    def test_retired_sha256_row_rejects_the_stored_value(self):
        # The row must not fall through to the plaintext comparison, where
        # anyone holding the stored string could sign in with it.
        node, ex = self._auth(RETIRED_ROW, RETIRED_ROW)
        self.assertIsNone(node)
        ex.assert_not_called()

    def test_wrong_key_rejected_without_write(self):
        node, ex = self._auth(registry._hash_api_key("secret-key"), "nope")
        self.assertIsNone(node)
        ex.assert_not_called()

    def test_plaintext_row_still_upgrades(self):
        node, ex = self._auth("secret-key", "secret-key")
        self.assertIsNotNone(node)
        written = ex.call_args[0][1][0]
        self.assertTrue(written.startswith("scrypt$"))
        self.assertTrue(registry._verify_api_key("secret-key", written))
        self.assertIsNone(self._auth("secret-key", "wrong")[0])


class RegistrationHashTest(unittest.TestCase):
    def _register(self):
        info = {"latitude": 40.0, "longitude": -75.0,
                "telescope_model": "Seestar S50"}
        with mock.patch.object(registry.db, "query_one", return_value=None), \
             mock.patch.object(registry.db, "execute") as ex, \
             mock.patch.object(registry, "fetch_light_pollution",
                               return_value=(20.0, 4)):
            creds = registry.register_node(info)
        return creds, ex

    def test_registration_stores_scrypt_hash(self):
        creds, ex = self._register()
        written = ex.call_args[0][1][1]
        self.assertTrue(written.startswith("scrypt$"))
        self.assertTrue(registry._verify_api_key(creds["api_key"], written))

    def test_recovery_issues_scrypt_hash(self):
        row = {"node_id": "n1", "recovery_secret": "rec-tok"}
        with mock.patch.object(registry.db, "query_one", return_value=row), \
             mock.patch.object(registry.db, "execute") as ex:
            creds = registry.rekey_node("n1", "rec-tok")
        self.assertIsNotNone(creds)
        written = ex.call_args[0][1][0]
        self.assertTrue(written.startswith("scrypt$"))
        self.assertTrue(registry._verify_api_key(creds["api_key"], written))


class JitterTest(unittest.TestCase):
    def test_jitter_bounds_and_spread(self):
        from src.cloud_communicator import _jittered
        vals = [_jittered(60.0) for _ in range(500)]
        self.assertTrue(all(54.0 <= v <= 66.0 for v in vals))
        self.assertGreater(max(vals) - min(vals), 6.0)
        self.assertEqual(_jittered(0), 0)


if __name__ == "__main__":
    unittest.main()
