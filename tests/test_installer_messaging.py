#!/usr/bin/env python3
"""What the installer tells a member, and what it opens when it finishes.

This drifted once already: the product moved to being driven by conversation
while the installer went on describing the desktop app as "your control
surface" and opening it on completion. A member installed it and was handed the
retired interface.

Copy is easy to leave behind because nothing fails when it is wrong, so the
claims that would embarrass us are pinned here.

Run with:  python3 -m pytest tests/test_installer_messaging.py
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WELCOME = (REPO / "build/macos/resources/welcome.html").read_text()
POSTINSTALL = (REPO / "build/macos/postinstall.sh").read_text()


class WelcomeTest(unittest.TestCase):

    def test_it_does_not_call_the_desktop_app_the_control_surface(self):
        """The sentence that sent a member to the retired app."""
        self.assertNotIn("The app is your control surface", WELCOME)
        self.assertNotIn("Telescope Net desktop app", WELCOME)

    def test_it_says_you_run_it_by_asking(self):
        self.assertIn("asking", WELCOME.lower())

    def test_it_leaves_station_mode_to_the_setup_window(self):
        """The setup window walks through Station Mode with pictures, so the
        welcome pane does not repeat the instructions."""
        self.assertIn("setup window", WELCOME.lower())
        self.assertNotIn("Station Mode", WELCOME)

    def test_it_names_claude_desktop_and_nothing_else(self):
        """One supported path. Every "or Cursor, or Windsurf" is a sentence
        somebody has to decide whether applies to them."""
        self.assertIn("Claude Desktop", WELCOME)
        for other in ("Cursor", "Windsurf"):
            self.assertNotIn(other, WELCOME)

    def test_it_names_chatgpt_desktop_not_web(self):
        """Only the desktop app reaches a telescope on a home network."""
        self.assertIn("ChatGPT desktop", WELCOME)
        self.assertNotIn("ChatGPT on the web", WELCOME)


class PostinstallTest(unittest.TestCase):

    def test_it_opens_only_the_setup_assistant(self):
        """It opened the retired desktop app once. The only thing it may open
        is the one-time assistant, which deletes itself."""
        opened = re.findall(r"/usr/bin/open\s+(\S+)", POSTINSTALL)
        # Once per branch: run as the member (per-user install) or as root.
        self.assertEqual(set(opened), {'"${SETUP_APP}";'})
        self.assertNotIn('echo "Desktop app:', POSTINSTALL)

    def test_the_closing_summary_says_what_to_say(self):
        self.assertIn("connect my telescope", POSTINSTALL)

    def test_the_gatekeeper_self_heal_is_still_there(self):
        """Upgrades from installs that shipped the app can still leave a
        renamed folder in /Applications."""
        self.assertIn("localized", POSTINSTALL.lower())

    def test_registration_still_runs(self):
        self.assertIn("--register-mcp", POSTINSTALL)


if __name__ == "__main__":
    unittest.main()


BUILD_DMG = (REPO / "build/macos/build_dmg.sh").read_text()
RELEASE = (REPO / ".github/workflows/release.yml").read_text()


class NoDesktopAppTest(unittest.TestCase):
    """The desktop app is retired, so nothing should build, sign, stage or
    publish it. Two control surfaces in /Applications is worse than one, and
    the one being shipped would be the one we are moving away from."""

    def test_the_package_does_not_stage_the_app(self):
        for marker in ("HAS_DESKTOP_APP", "FLUTTER_APP_SOURCE",
                       "DESKTOP_BUNDLE_DIR"):
            self.assertNotIn(marker, BUILD_DMG)

    def test_the_build_no_longer_fails_without_a_flutter_app(self):
        """It used to exit 1 if the app was missing, which would now break
        every release."""
        self.assertNotIn("Flutter member app not found", BUILD_DMG)

    def test_the_release_does_not_build_flutter(self):
        """The job, not the word -- the header comment legitimately explains
        why the app is no longer built."""
        import yaml
        jobs = yaml.safe_load(RELEASE)["jobs"]
        self.assertNotIn("flutter-macos", jobs)
        for name, job in jobs.items():
            steps = yaml.dump(job.get("steps", []))
            self.assertNotIn("flutter build", steps, f"{name} still builds it")
            self.assertNotIn("subosito/flutter-action", steps)

    def test_the_release_publishes_only_the_installer(self):
        self.assertNotIn("TelescopeNet-macos.app.zip", RELEASE)

    def test_the_node_agent_is_still_built_and_shipped(self):
        self.assertIn("TelescopeNetNode", BUILD_DMG)
        self.assertIn("node-agent-macos", RELEASE)

    def test_the_build_points_at_the_chat_page(self):
        self.assertIn("/chat", BUILD_DMG)


class OpeningTest(unittest.TestCase):
    """The installer opens the setup assistant after every install.

    It once opened a browser before the agent had bound its port, and got a
    refused connection. The assistant waits and retries by itself.
    """

    def test_setup_opens_again_after_it_trashed_itself(self):
        """A saved sign-in must not suppress the setup window. The assistant
        trashes itself when finished, so a reinstall is how a member runs setup
        again; checking mcp_session made it never open again."""
        self.assertNotIn(".telescopenet/mcp_session", POSTINSTALL)
        self.assertNotIn('rm -rf "${SETUP_APP}"', POSTINSTALL)

    def test_the_assistant_waits_for_the_agent(self):
        swift = (REPO / "build/macos/setup_assistant/main.swift").read_text()
        self.assertIn("didFailProvisionalNavigation", swift)

    def test_it_still_waits_for_the_agent(self):
        """So the closing message can say whether it actually came up."""
        self.assertIn("AGENT_READY", POSTINSTALL)
        self.assertIn("seq 1 60", POSTINSTALL)

    def test_it_says_what_to_do_if_the_agent_never_came_up(self):
        self.assertIn("still", POSTINSTALL)
        self.assertIn("Claude Desktop", POSTINSTALL)

    def test_it_tells_them_to_restart_claude(self):
        """It only notices new tools when it starts."""
        self.assertIn("Quit and reopen Claude Desktop", POSTINSTALL)


CONCLUSION = (REPO / "build/macos/resources/conclusion.html").read_text()


class ConclusionTest(unittest.TestCase):
    """The last thing a member sees.

    Everything postinstall.sh echoes goes to an installer log nobody opens, so
    without this pane the install ends on macOS's generic "successful" and no
    indication of what to do next.
    """

    def test_the_installer_shows_a_conclusion_pane(self):
        self.assertIn("<conclusion", BUILD_DMG)
        self.assertIn("conclusion.html", BUILD_DMG)

    def test_it_says_exactly_what_to_say(self):
        self.assertIn("connect my telescope", CONCLUSION)

    def test_it_says_where_to_say_it(self):
        self.assertIn("Claude Desktop", CONCLUSION)

    def test_it_leaves_assistant_install_to_the_setup_window(self):
        """The setup window offers both downloads and waits for them, so the
        conclusion pane does not repeat the download instructions."""
        setup_ui = (REPO / "src/setup_ui/index.html").read_text()
        self.assertIn("https://claude.ai/download", setup_ui)
        self.assertIn("https://openai.com/chatgpt/desktop/", setup_ui)
        self.assertNotIn("claude.ai/download", CONCLUSION)

    def test_it_leaves_station_mode_to_the_setup_window(self):
        """The setup window walks through Station Mode with pictures, so the
        installer does not repeat the warning on every pane."""
        self.assertIn("setup window", CONCLUSION.lower())
        self.assertNotIn("Station Mode", CONCLUSION)

    def test_it_tells_them_to_restart_claude(self):
        """The invisible step: it only notices new tools on start."""
        self.assertIn("quit it completely and open it", CONCLUSION.lower())

    def test_it_covers_claude_dropping_the_telescope_on_the_way_out(self):
        """The first real install failed this way: Claude rewrote its settings
        and took our entry with it, so the member had no tools at all."""
        self.assertIn("puts it back", CONCLUSION)

    def test_it_says_where_to_go_when_stuck(self):
        self.assertIn("info@boundlessskies.org", CONCLUSION)


import xml.etree.ElementTree as ET


class DistributionResourcesTest(unittest.TestCase):
    """distribution.xml must only name installer resources that exist (#118).

    v1.0.82's GUI install failed on Starfront with Installer complaining about a
    missing license and background image. The checked-in resources directory
    only has welcome.html + conclusion.html; the distribution heredoc must not
    grow license/background tags without those files, and every file= attribute
    must resolve.
    """

    def _distribution_xml_template(self) -> str:
        """The heredoc body productbuild consumes (VERSION left as the shell var)."""
        text = BUILD_DMG
        start = text.index('cat > "${DIST_DIR}/distribution.xml" <<EOF\n') + len(
            'cat > "${DIST_DIR}/distribution.xml" <<EOF\n')
        end = text.index("\nEOF\n", start)
        return text[start:end].replace("${VERSION}", "0.0.0").replace(
            "${APP_NAME}", "TelescopeNetNode")

    def test_distribution_xml_is_well_formed(self):
        root = ET.fromstring(self._distribution_xml_template())
        self.assertTrue(root.tag.endswith("installer-gui-script"))

    def test_no_license_or_background_elements(self):
        """Do not reference resources we do not ship."""
        root = ET.fromstring(self._distribution_xml_template())
        tags = {elem.tag.split("}")[-1] for elem in root.iter()}
        for forbidden in ("license", "background", "background-darkAqua"):
            self.assertNotIn(forbidden, tags)

    def test_every_file_attribute_exists_in_resources(self):
        root = ET.fromstring(self._distribution_xml_template())
        resources = REPO / "build/macos/resources"
        missing = []
        for elem in root.iter():
            path = elem.get("file")
            if path is None:
                continue
            if not (resources / path).is_file():
                missing.append(path)
        self.assertEqual(missing, [], f"distribution references missing files: {missing}")

    def test_build_script_stages_only_existing_welcome_and_conclusion(self):
        """Fail-loud checks so a deleted resource breaks the build, not install."""
        self.assertIn("welcome.html", BUILD_DMG)
        self.assertIn("conclusion.html", BUILD_DMG)
        self.assertIn("refusing to build a broken installer", BUILD_DMG)
        self.assertIn("pkg_resources", BUILD_DMG)

    def test_resources_dir_has_no_orphan_license_or_background(self):
        """If someone adds license/background files later, wire them into the XML
        deliberately — do not leave half of the pair around to confuse the next
        editor."""
        resources = REPO / "build/macos/resources"
        names = {p.name for p in resources.iterdir() if p.is_file()}
        self.assertEqual(names, {"welcome.html", "conclusion.html"})