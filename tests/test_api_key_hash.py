"""API-key hashing: fast sha256 for new keys, legacy scrypt rows still work
and are upgraded on the first successful authentication."""

import time
import unittest
from unittest import mock

from cloud import registry


class ApiKeyHashTest(unittest.TestCase):
    def test_new_hash_is_fast_format_and_verifies(self):
        h = registry._hash_api_key("k" * 43)
        self.assertTrue(h.startswith("sha256$"))
        self.assertTrue(registry._verify_api_key("k" * 43, h))
        self.assertFalse(registry._verify_api_key("x" * 43, h))
        self.assertFalse(registry._verify_api_key("", h))

    def test_verify_is_orders_of_magnitude_cheaper_than_scrypt(self):
        fast = registry._hash_api_key("a" * 43)
        slow = registry._hash_api_key_scrypt("a" * 43)
        t0 = time.perf_counter()
        for _ in range(50):
            registry._verify_api_key("a" * 43, fast)
        fast_s = time.perf_counter() - t0
        t0 = time.perf_counter()
        for _ in range(5):
            registry._verify_api_key("a" * 43, slow)
        slow_s = (time.perf_counter() - t0) * 10   # normalise to 50 calls
        self.assertLess(fast_s * 20, slow_s)

    def _auth(self, stored, presented):
        row = {"node_id": "n1", "api_key": stored}
        with mock.patch.object(registry.db, "query_one", return_value=row), \
             mock.patch.object(registry.db, "execute") as ex:
            return registry.authenticate("n1", presented), ex

    def test_legacy_scrypt_row_authenticates_then_upgrades(self):
        legacy = registry._hash_api_key_scrypt("secret-key")
        node, ex = self._auth(legacy, "secret-key")
        self.assertIsNotNone(node)
        ex.assert_called_once()
        self.assertTrue(ex.call_args[0][1][0].startswith("sha256$"))

    def test_legacy_scrypt_wrong_key_rejected_without_write(self):
        legacy = registry._hash_api_key_scrypt("secret-key")
        node, ex = self._auth(legacy, "nope")
        self.assertIsNone(node)
        ex.assert_not_called()

    def test_fast_row_authenticates_without_write(self):
        node, ex = self._auth(registry._hash_api_key("secret-key"), "secret-key")
        self.assertIsNotNone(node)
        ex.assert_not_called()

    def test_plaintext_row_still_upgrades(self):
        node, ex = self._auth("secret-key", "secret-key")
        self.assertIsNotNone(node)
        self.assertTrue(ex.call_args[0][1][0].startswith("sha256$"))
        self.assertIsNone(self._auth("secret-key", "wrong")[0])


class JitterTest(unittest.TestCase):
    def test_jitter_bounds_and_spread(self):
        from src.cloud_communicator import _jittered
        vals = [_jittered(60.0) for _ in range(500)]
        self.assertTrue(all(54.0 <= v <= 66.0 for v in vals))
        self.assertGreater(max(vals) - min(vals), 6.0)
        self.assertEqual(_jittered(0), 0)


if __name__ == "__main__":
    unittest.main()
