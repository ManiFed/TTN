"""User-level install: the Claude configs follow the app wherever it lives.

Issue #256: both Claude Desktop and Claude Code pointed at
/Applications/TelescopeNetNode.app after the app had moved, so the MCP could
not start ("ENOENT posix_spawn"). Desktop's entry is rewritten from the
running agent's own path; a hand-made Claude Code entry is repointed.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import install_location
from telescope_mcp import register_client as reg

OLD = "/Applications/TelescopeNetNode.app/Contents/MacOS/TelescopeNetNode"
NEW = "/Users/m/Applications/TelescopeNetNode.app/Contents/MacOS/TelescopeNetNode"


class ClaudeCodeRepointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / ".claude.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, data):
        self.path.write_text(json.dumps(data))
        os.chmod(self.path, 0o600)

    def test_moved_app_is_repointed_everywhere_and_args_kept(self):
        self.write({
            "oauthAccount": {"x": 1},
            "mcpServers": {"telescope-net": {"command": OLD, "args": ["--mcp"]},
                           "other": {"command": "/bin/other"}},
            "projects": {"/p": {"mcpServers": {"telescope-net": {
                "command": OLD, "args": ["--mcp", "--data-dir", "/d"]}}}},
        })
        ok, msg = reg.repoint_claude_code(NEW, self.path)
        self.assertTrue(ok)
        self.assertIn("2 telescope-net entries", msg)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["mcpServers"]["telescope-net"],
                         {"command": NEW, "args": ["--mcp"]})
        self.assertEqual(data["projects"]["/p"]["mcpServers"]["telescope-net"]["args"],
                         ["--mcp", "--data-dir", "/d"])
        self.assertEqual(data["mcpServers"]["other"], {"command": "/bin/other"})
        self.assertEqual(data["oauthAccount"], {"x": 1})
        # The member's sign-in file stays private.
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_rewrite_is_never_readable_by_others_even_with_a_loose_umask(self):
        self.write({"mcpServers": {"telescope-net": {"command": OLD}}})
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst)

        old_umask = os.umask(0o022)
        try:
            with patch.object(reg.os, "replace", spy):
                reg.repoint_claude_code(NEW, self.path)
        finally:
            os.umask(old_umask)
        self.assertEqual(seen, [0o600])

    def test_nothing_is_added_when_the_member_never_configured_it(self):
        self.write({"mcpServers": {"other": {"command": "/bin/other"}}})
        before = self.path.read_text()
        self.assertEqual(reg.repoint_claude_code(NEW, self.path), (True, ""))
        self.assertEqual(self.path.read_text(), before)

    def test_source_checkout_entries_are_left_alone(self):
        entry = {"command": "/usr/bin/python3", "args": ["-m", "src.main_service", "--mcp"]}
        self.write({"mcpServers": {"telescope-net": entry}})
        reg.repoint_claude_code(NEW, self.path)
        self.assertEqual(json.loads(self.path.read_text())["mcpServers"]["telescope-net"], entry)

    def test_dev_command_never_rewrites(self):
        self.write({"mcpServers": {"telescope-net": {"command": OLD}}})
        self.assertEqual(reg.repoint_claude_code("/venv/bin/python", self.path), (True, ""))

    def test_unparseable_file_is_refused(self):
        self.path.write_text("{nope")
        ok, msg = reg.repoint_claude_code(NEW, self.path)
        self.assertFalse(ok)
        self.assertEqual(self.path.read_text(), "{nope")

    def test_missing_file_is_fine(self):
        self.assertEqual(reg.repoint_claude_code(NEW, self.path), (True, ""))


class InstallLocationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.system = self.root / "Applications"
        self.patches = [
            patch.object(install_location, "user_applications",
                         return_value=self.home / "Applications"),
            patch.object(install_location, "SYSTEM_APPLICATIONS", self.system),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def make(self, folder: Path, name="TelescopeNetNode.app") -> Path:
        app = folder / name
        exe = install_location.executable(app)
        exe.parent.mkdir(parents=True)
        exe.write_text("x")
        return app

    def test_user_install_is_preferred(self):
        user = self.make(self.home / "Applications")
        self.make(self.system)
        self.assertEqual(install_location.installed_app(), user)
        self.assertEqual(install_location.stale_system_copy(), self.system / "TelescopeNetNode.app")

    def test_running_copy_wins_whatever_its_name(self):
        running = self.make(self.home / "Applications", "TelescopeNetNode-1.0.156.app")
        self.assertEqual(install_location.installed_app(running), running)

    def test_system_only_install_is_found_and_not_stale(self):
        system = self.make(self.system)
        self.assertEqual(install_location.installed_app(), system)
        self.assertIsNone(install_location.stale_system_copy())

    def test_nothing_installed(self):
        self.assertIsNone(install_location.installed_app())
        self.assertIsNone(install_location.installed_executable())


REPO = Path(__file__).resolve().parent.parent
MACOS = REPO / "build" / "macos"


class PackageIsPerUserTest(unittest.TestCase):
    """The .pkg must never ask for an administrator password."""

    def distribution(self):
        import re
        import xml.etree.ElementTree as ET
        text = (MACOS / "build_dmg.sh").read_text()
        start = re.escape('cat > "${DIST_DIR}/distribution.xml" <<EOF') + r"\n"
        m = re.search(start + r"(.*?)\nEOF\n", text, re.S)
        self.assertIsNotNone(m, "distribution.xml heredoc not found")
        xml = m.group(1).replace("${VERSION}", "1.0.0").replace("${APP_NAME}", "TelescopeNetNode")
        return ET.fromstring(xml)

    def test_only_the_current_user_home_domain_is_enabled(self):
        root = self.distribution()
        domains = root.findall("domains")
        self.assertEqual(len(domains), 1)
        self.assertEqual(domains[0].get("enable_currentUserHome"), "true")
        self.assertEqual(domains[0].get("enable_localSystem"), "false")
        self.assertEqual(domains[0].get("enable_anywhere"), "false")
        # rootVolumeOnly forces a system-volume (admin) install.
        self.assertIsNone(root.find("options").get("rootVolumeOnly"))

    def test_scripts_parse(self):
        import subprocess
        for name in ("postinstall.sh", "preinstall.sh", "uninstall.sh"):
            subprocess.run(["bash", "-n", str(MACOS / name)], check=True)

    def test_launch_agent_points_at_the_installed_app_not_a_fixed_path(self):
        plist = (MACOS / "com.boundlessskies.nodeagent.plist").read_text()
        self.assertIn("<string>__APP__/Contents/MacOS/TelescopeNetNode</string>", plist)
        self.assertNotIn("<string>/Applications/", plist)
        post = (MACOS / "postinstall.sh").read_text()
        self.assertIn("s|__APP__|", post)

    def test_postinstall_works_without_root(self):
        post = (MACOS / "postinstall.sh").read_text()
        # Root-only steps are guarded; user-side commands keep the member's HOME.
        self.assertIn('if [ "$(id -u)" -eq 0 ]; then', post)
        self.assertIn('sudo -u "${INSTALL_USER}" -H "$@"', post)
        self.assertNotIn("with administrator privileges", post)
        self.assertNotIn('APP_DIR="/Applications/TelescopeNetNode.app"', post)
        for line in post.splitlines():
            stripped = line.strip()
            if stripped.startswith(("pmset", "chown")):
                # Only ever inside an AS_ROOT branch (checked by indentation).
                self.assertTrue(line.startswith("    "), line)


class StarCatalogNeedsNoAdminTest(unittest.TestCase):
    def test_bundled_catalog_goes_to_the_members_folder(self):
        from src import astap_db
        from telescope_mcp.tools import star_catalog
        with tempfile.TemporaryDirectory() as td:
            payload = Path(td) / "payload"
            payload.mkdir()
            (payload / "d05_0101.001").write_text("db")
            user_dir = Path(td) / "user" / "astap"
            with patch.object(star_catalog, "_USER_CATALOG_DIR", user_dir), \
                    patch.dict(astap_db.CATALOG_DIRS, {"Darwin": [user_dir]}), \
                    patch.object(star_catalog.platform, "system", return_value="Darwin"), \
                    patch.object(star_catalog, "_bundled_catalog_payload", return_value=payload), \
                    patch("subprocess.run", side_effect=AssertionError("no subprocess")):
                result = star_catalog.install_catalog("d05")
            self.assertTrue(result["installed"], result)
            self.assertTrue((user_dir / "d05_0101.001").is_file())

    def test_the_members_folder_is_searched_first(self):
        from src import astap_db
        self.assertEqual(astap_db.CATALOG_DIRS["Darwin"][0], astap_db.USER_CATALOG_DIR)
        self.assertTrue(str(astap_db.USER_CATALOG_DIR).startswith(str(Path.home())))


class KeychainNeverPromptsTest(unittest.TestCase):
    def test_legacy_read_switches_keychain_dialogs_off_first(self):
        from src import credential_store as cs
        order = []
        with tempfile.TemporaryDirectory() as td:
            cwd = os.getcwd()
            os.chdir(td)
            try:
                cs.reset_for_tests()
                with patch.object(cs, "disable_keychain_ui",
                                  side_effect=lambda: order.append("ui_off") or True), \
                        patch.object(cs.keyring, "get_password",
                                     side_effect=lambda *a: order.append("read")):
                    cs.get_password("cloud-api-key")
            finally:
                cs.reset_for_tests()
                os.chdir(cwd)
        self.assertEqual(order[:2], ["ui_off", "read"])

    def test_files_are_private(self):
        from src import credential_store as cs
        with tempfile.TemporaryDirectory() as td:
            cwd = os.getcwd()
            os.chdir(td)
            try:
                cs.reset_for_tests()
                cs.set_password("cloud-api-key", "sekret")
                for p in (Path("data/credentials.enc"), Path("data/.node_credential_key")):
                    self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)
                self.assertEqual(stat.S_IMODE(Path("data").stat().st_mode), 0o700)
                self.assertNotIn(b"sekret", Path("data/credentials.enc").read_bytes())
            finally:
                cs.reset_for_tests()
                os.chdir(cwd)

    def test_disable_keychain_ui_is_harmless_off_macos(self):
        from src import credential_store as cs
        with patch.object(cs.sys, "platform", "linux"), \
                patch.object(cs, "_keychain_ui_disabled", False):
            self.assertFalse(cs.disable_keychain_ui())


class DoctorNamesTheRealInstallTest(unittest.TestCase):
    def test_moved_app_gets_the_real_path_as_the_fix(self):
        from telescope_mcp import doctor
        cfg = {"mcpServers": {"telescope-net": {"command": OLD, "args": ["--mcp"]}}}
        with patch.object(doctor.register_client, "config_path", return_value=Path("/x")), \
                patch.object(doctor.register_client, "load", return_value=(cfg, None)), \
                patch.object(doctor, "_installed_executable", return_value=Path(NEW)):
            result = doctor._command_starts()
        self.assertEqual(result["status"], doctor.BAD)
        self.assertIn(NEW, result["detail"])
        self.assertIn("--register-mcp", result["fix"])


if __name__ == "__main__":
    unittest.main()
