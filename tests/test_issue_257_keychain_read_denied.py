"""Issue #257: a refused keychain read must not silently lose the cloud key.

Starfront 2026-12-10: NodeAgent launched from ~/Applications, macOS asked to
use the System keychain, the prompt was denied, the read failed with
"Keychain Access Denied" (-128) and the node came up signed out.
"""
from unittest.mock import patch

import keyring

from src import credential_store as cs
from tests.gauntlet.util import TempCwdTestCase

DENIED = keyring.errors.KeyringError("Keychain Access Denied (-128)")


class KeychainReadDeniedTest(TempCwdTestCase):
    def setUp(self):
        super().setUp()
        cs.reset_for_tests()

    def tearDown(self):
        cs.reset_for_tests()
        super().tearDown()

    def test_saved_key_is_read_from_the_file_without_asking_the_keychain(self):
        with patch.object(keyring, "set_password") as put:
            self.assertEqual(cs.set_password("cloud-api-key", "sekret"), "encrypted_file")
        put.assert_not_called()
        with patch.object(keyring, "get_password", side_effect=DENIED) as get:
            self.assertEqual(cs.get_password("cloud-api-key"), "sekret")
        get.assert_not_called()
        snap = cs.status_snapshot()
        self.assertFalse(snap["credential_store_read_denied"])
        self.assertEqual(snap["credential_store_backend"], "encrypted_file")
        self.assertIsNone(snap["credential_store_problem"])

    def test_a_keychain_only_key_is_moved_to_the_file(self):
        # Installs from before the file store held the key only in the
        # keychain; the first read moves it and removes the keychain copy.
        with patch.object(keyring, "get_password", return_value="old-install-key"), \
                patch.object(keyring, "delete_password") as delete:
            self.assertEqual(cs.get_password("cloud-api-key"), "old-install-key")
        delete.assert_called_once_with("the-telescope-node", "cloud-api-key")
        cs.reset_for_tests()
        with patch.object(keyring, "get_password", side_effect=DENIED) as get:
            self.assertEqual(cs.get_password("cloud-api-key"), "old-install-key")
        get.assert_not_called()

    def test_denied_with_no_copy_says_why(self):
        with patch.object(keyring, "get_password", side_effect=DENIED):
            self.assertIsNone(cs.get_password("cloud-api-key"))
        problem = cs.status_snapshot()["credential_store_problem"]
        self.assertIn("keychain access was denied", problem)
        self.assertIn("not signed in to the cloud", problem)
        self.assertIn("never shows", problem)

    def test_interaction_not_allowed_counts_as_denied(self):
        # What a read returns once keychain dialogs are switched off.
        silent = keyring.errors.KeyringError(
            "Can't fetch password from system (-25308, 'User interaction is not allowed.')")
        with patch.object(keyring, "get_password", side_effect=silent):
            self.assertIsNone(cs.get_password("cloud-api-key"))
        self.assertTrue(cs.status_snapshot()["credential_store_read_denied"])

    def test_valid_api_key_with_missing_recovery_token_is_still_signed_in(self):
        # install_credentials() accepts credentials without a recovery token,
        # so a denied read of that optional account must not read as signed out.
        cs.set_password("cloud-api-key", "sekret")
        with patch.object(keyring, "get_password", side_effect=DENIED):
            self.assertEqual(cs.get_password("cloud-api-key"), "sekret")
            self.assertIsNone(cs.get_password("cloud-recovery-token"))
        snap = cs.status_snapshot()
        problem = snap["credential_store_problem"]
        self.assertTrue(snap["credential_store_read_denied"])
        self.assertEqual(snap["credential_store_backend"], "encrypted_file")
        self.assertNotIn("not signed in", problem)
        self.assertIn("node is signed in", problem)
        self.assertIn("recovery token", problem)

    def test_recovery_token_read_order_does_not_matter(self):
        cs.set_password("cloud-api-key", "sekret")
        with patch.object(keyring, "get_password", side_effect=DENIED):
            self.assertIsNone(cs.get_password("cloud-recovery-token"))
            self.assertEqual(cs.get_password("cloud-api-key"), "sekret")
        self.assertNotIn("not signed in", cs.status_snapshot()["credential_store_problem"])

    def test_missing_api_key_is_signed_out_even_with_a_recovery_token(self):
        cs.set_password("cloud-recovery-token", "recover")
        with patch.object(keyring, "get_password", side_effect=DENIED):
            self.assertIsNone(cs.get_password("cloud-api-key"))
            self.assertEqual(cs.get_password("cloud-recovery-token"), "recover")
        self.assertIn("not signed in to the cloud",
                      cs.status_snapshot()["credential_store_problem"])

    def test_the_keychain_is_not_asked_again_after_a_denial(self):
        with patch.object(keyring, "get_password", side_effect=DENIED) as get:
            cs.get_password("cloud-api-key")
            cs.get_password("cloud-recovery-token")
            cs.get_password("cloud-api-key")
        self.assertEqual(get.call_count, 1)
        with patch.object(keyring, "set_password") as put:
            self.assertEqual(cs.set_password("cloud-api-key", "fresh"), "encrypted_file")
            cs.set_password("cloud-recovery-token", "fresh-recovery")
        put.assert_not_called()
        self.assertEqual(cs.get_password("cloud-api-key"), "fresh")
        self.assertNotIn("not signed in", cs.status_snapshot()["credential_store_problem"])

    def test_an_empty_keychain_is_looked_at_once(self):
        with patch.object(keyring, "get_password", return_value=None) as get:
            for _ in range(5):
                self.assertIsNone(cs.get_password("cloud-api-key"))
        self.assertEqual(get.call_count, 1)

    def test_other_read_errors_still_try_the_keychain_next_time(self):
        glitch = keyring.errors.KeyringError("temporary glitch")
        with patch.object(keyring, "get_password", side_effect=glitch) as get:
            cs.get_password("cloud-api-key")
            cs.get_password("cloud-api-key")
        self.assertEqual(get.call_count, 2)
        self.assertFalse(cs.status_snapshot()["credential_store_read_denied"])

    def test_read_denial_patterns(self):
        for text in ("Keychain Access Denied", "(-128, 'errSecUserCanceled')",
                     "User canceled the operation", "errSecAuthFailed -25293",
                     "(-25308, 'User interaction is not allowed.')"):
            self.assertTrue(cs.is_keychain_read_denied(keyring.errors.KeyringError(text)), text)
        self.assertFalse(cs.is_keychain_read_denied(keyring.errors.KeyringError("item not found")))


class McpSignedOutReasonTest(TempCwdTestCase):
    """The MCP says why a chat is signed out (#257)."""

    def test_no_saved_sign_in(self):
        from pathlib import Path
        from telescope_mcp import session_store
        reason = session_store.missing_reason(Path("nope"), "https://a.example")
        self.assertIn("no saved sign-in", reason)

    def test_saved_sign_in_for_another_cloud(self):
        from pathlib import Path
        from telescope_mcp import session_store
        path = Path("mcp_session")
        session_store.save("tok", path, cloud_base="https://b.example")
        reason = session_store.missing_reason(path, "https://a.example")
        self.assertIn("https://b.example", reason)
        self.assertNotIn("tok", reason.replace("https://b.example", ""))

    def test_auth_status_includes_the_reason(self):
        import asyncio
        import json
        from pathlib import Path
        from telescope_mcp.client import CloudClient
        from telescope_mcp.cloud_server import build_server
        with patch.dict("os.environ", {"TELESCOPE_MCP_TOKEN": ""}):
            client = CloudClient(base="https://a.example",
                                 session_path=Path("mcp_session"))
            result = asyncio.run(build_server(client).call_tool("auth_status", {}))
        text = "".join(getattr(c, "text", "") for c in getattr(result, "content", []))
        self.assertIn("no saved sign-in", text)
