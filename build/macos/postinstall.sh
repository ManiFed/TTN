#!/bin/bash
# The Telescope Net Node Agent — macOS postinstall script
#
# Called by the macOS .pkg installer after the payload is copied. (pkgbuild
# requires this file to be staged as "postinstall" with no extension — see
# build_dmg.sh.)
#
# NO ADMINISTRATOR PASSWORD. The package installs only into the member's own
# home folder (distribution.xml: <domains enable_currentUserHome="true"
# enable_localSystem="false"/>), so Installer runs this script as the member,
# not root, and never asks for an admin name and password. The app lands in
# ~/Applications/TelescopeNetNode.app. Everything below therefore works as an
# ordinary user. It still copes with being run as root (an older system-wide
# package, or a hand-run "sudo installer"), in which case it acts for the
# console user and never leaves root-owned files in their home.
#
# This script:
#   1. Works out whose install this is and where the app landed
#   2. Creates that user's data directory and config.yaml
#   3. Retires an old /Applications copy when that needs no password
#   4. Registers the MCP server with Claude Desktop (and repoints Claude Code)
#   5. Installs the star catalog into the member's own Library
#   6. Installs and starts the LaunchAgent in the user's gui/<uid> domain
#   7. Opens the one-time setup assistant

set -e

echo "=== The Telescope Net Node Agent — postinstall ==="

# ── Whose install, and where did the app land? ────────────────────────────────
if [ "$(id -u)" -eq 0 ]; then
    AS_ROOT=1
    INSTALL_USER="$(stat -f %Su /dev/console 2>/dev/null || true)"
    if [ -z "${INSTALL_USER}" ] || [ "${INSTALL_USER}" = "root" ] || [ "${INSTALL_USER}" = "loginwindow" ]; then
        echo "ERROR: no console user logged in -- cannot install a per-user LaunchAgent."
        echo "Log in to the Mac's desktop session and re-run this installer."
        exit 1
    fi
else
    AS_ROOT=0
    INSTALL_USER="$(id -un)"
fi
INSTALL_UID="$(id -u "${INSTALL_USER}")"
USER_HOME="$(dscl . -read /Users/"${INSTALL_USER}" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
if [ -z "${USER_HOME}" ]; then
    USER_HOME="${HOME}"
fi

# Run a command as the member: directly when we already are them, otherwise
# with their own HOME (-H). Without -H, sudo keeps root's HOME, and anything
# touching the keychain or ~/Library would act on root's -- which is how the
# node once ended up asking for the *System* keychain (#257).
as_user() {
    if [ "${AS_ROOT}" -eq 1 ]; then
        sudo -u "${INSTALL_USER}" -H "$@"
    else
        "$@"
    fi
}
# launchctl in the member's GUI session.
user_launchctl() {
    if [ "${AS_ROOT}" -eq 1 ]; then
        launchctl asuser "${INSTALL_UID}" launchctl "$@"
    else
        launchctl "$@"
    fi
}

# $2 is the install destination: the home folder for a per-user install, "/"
# for an old system-wide one. Find the app wherever the payload actually went.
APP_ROOT=""
for candidate in "${2%/}/Applications" "${USER_HOME}/Applications" "/Applications"; do
    if [ -x "${candidate}/TelescopeNetNode.app/Contents/MacOS/TelescopeNetNode" ]; then
        APP_ROOT="${candidate}"
        break
    fi
done
if [ -z "${APP_ROOT}" ]; then
    echo "ERROR: TelescopeNetNode.app was not found after the copy step."
    exit 1
fi
APP_DIR="${APP_ROOT}/TelescopeNetNode.app"
DESKTOP_APP="${APP_ROOT}/TelescopeNet.app"
echo "Installing for ${INSTALL_USER} (uid ${INSTALL_UID}, home ${USER_HOME})"
echo "App: ${APP_DIR}"

DATA_DIR="${USER_HOME}/Library/Application Support/TelescopeNet/NodeAgent"
LOG_DIR="${USER_HOME}/Library/Logs/TelescopeNet"
PLIST_SRC="${APP_DIR}/Contents/Resources/com.telescopenet.nodeagent.plist"
PLIST_DEST="${USER_HOME}/Library/LaunchAgents/com.telescopenet.nodeagent.plist"

# ── Retire an old root-LaunchDaemon install (needs root; legacy only) ────────
OLD_PLIST="/Library/LaunchDaemons/com.telescopenet.nodeagent.plist"
OLD_DATA_DIR="/Library/Application Support/TelescopeNet/NodeAgent"
if [ -f "${OLD_PLIST}" ]; then
    if [ "${AS_ROOT}" -eq 1 ]; then
        echo "Retiring previous system-daemon install..."
        launchctl bootout system "${OLD_PLIST}" 2>/dev/null || true
        launchctl unload "${OLD_PLIST}" 2>/dev/null || true
        rm -f "${OLD_PLIST}"
    else
        echo "NOTE: an old system-wide service (${OLD_PLIST}) from 2026-07 or"
        echo "      earlier is still installed. It can only be stopped by an"
        echo "      administrator, and while it runs it holds port 5173, so the"
        echo "      new per-user service cannot start. Ask an administrator to"
        echo "      run:  sudo bash build/macos/uninstall.sh   (then re-open"
        echo "      this installer)."
    fi
fi
# Carry over node_id/pair_token/config from that install (readable by all).
if [ -d "${OLD_DATA_DIR}" ] && [ ! -d "${DATA_DIR}" ]; then
    as_user mkdir -p "$(dirname "${DATA_DIR}")"
    as_user cp -R "${OLD_DATA_DIR}" "${DATA_DIR}" 2>/dev/null || true
    echo "Migrated previous config/state from ${OLD_DATA_DIR}"
fi

# ── Create directories, owned by the member ───────────────────────────────────
for dir in "${DATA_DIR}" "${DATA_DIR}/data" "${DATA_DIR}/logs" \
        "${DATA_DIR}/fits_export" "${DATA_DIR}/aavso_submissions" \
        "${LOG_DIR}" "${USER_HOME}/Library/LaunchAgents"; do
    as_user mkdir -p "${dir}"
done
# Credentials live in data/ (src/credential_store.py): private to the member.
as_user chmod 700 "${DATA_DIR}/data"

# ── Write config.yaml ──────────────────────────────────────────────────────────
CONFIG="${DATA_DIR}/config.yaml"
# Template ships inside the .app bundle Resources (not app root).
TEMPLATE="${APP_DIR}/Contents/Resources/config.template.yaml"
if [ ! -f "${TEMPLATE}" ]; then
    # Older package layouts / fallbacks
    TEMPLATE="${APP_DIR}/config.template.yaml"
fi

if [ ! -f "${CONFIG}" ]; then
    if [ ! -f "${TEMPLATE}" ]; then
        echo "WARNING: config template missing — writing minimal config"
        printf "cloud:\n  enabled: true\n  url: 'https://api.thetelescope.net'\n" \
            | as_user tee "${CONFIG}" >/dev/null
    else
        as_user cp "${TEMPLATE}" "${CONFIG}"
        # Strip any leftover legacy activation-code placeholders.
        as_user sed -i '' "s/ACTIVATION_CODE_PLACEHOLDER//g" "${CONFIG}" 2>/dev/null || true
        echo "Config seeded — link from The Telescope Net app → Connect telescope"
    fi
fi
as_user chmod 600 "${CONFIG}"

# ── Let the agent update itself ───────────────────────────────────────────────
# The agent swaps its own bundle's Contents when a new release is out
# (src/self_update.py), so a fix reaches every node without the member
# reinstalling or typing a password. In ~/Applications the bundle is already
# theirs; a root-run install has to hand it over.
if [ "${AS_ROOT}" -eq 1 ]; then
    chown -R "${INSTALL_USER}:staff" "${APP_DIR}"
fi

# ── Stop whatever copy is running, wherever it lives ──────────────────────────
if [ -f "${PLIST_DEST}" ]; then
    user_launchctl bootout "gui/${INSTALL_UID}" "${PLIST_DEST}" 2>/dev/null || true
fi
as_user killall TelescopeNetNode 2>/dev/null || true

# ── Retire an old /Applications copy, when that needs no password ─────────────
# Earlier packages installed system-wide. Nothing points at that copy any
# more (the LaunchAgent and the Claude configs are rewritten below to use
# this one), so it is removed when this account may do so without an admin
# password: /Applications is writable (an admin account, or root) and every
# file in the old bundle is the member's. Otherwise it is left alone --
# harmless, and the member can drag it to the Trash when convenient.
SYSTEM_APP="/Applications/TelescopeNetNode.app"
if [ "${APP_DIR}" != "${SYSTEM_APP}" ] && [ -d "${SYSTEM_APP}" ]; then
    if as_user test -w /Applications && \
            [ -z "$(find "${SYSTEM_APP}" ! -user "${INSTALL_USER}" -print -quit 2>/dev/null)" ]; then
        as_user rm -rf "${SYSTEM_APP}" && \
            echo "Removed the old copy at ${SYSTEM_APP}; using ${APP_DIR}."
    else
        echo "NOTE: an older copy is still at ${SYSTEM_APP}. It is no longer"
        echo "      used. Drag it to the Trash whenever convenient."
    fi
fi
for old in "/Applications/Telescope Net Setup.app" "/Applications/TelescopeNet.app"; do
    if [ "${APP_ROOT}" != "/Applications" ] && [ -d "${old}" ] && as_user test -w /Applications && \
            [ -z "$(find "${old}" ! -user "${INSTALL_USER}" -print -quit 2>/dev/null)" ]; then
        as_user rm -rf "${old}" || true
    fi
done

# ── Register the MCP server with Claude Desktop ───────────────────────────────
# So members never hand-edit claude_desktop_config.json. That step is invisible
# in an installer, easy to get subtly wrong, and fails silently -- the tools
# simply never appear, with nothing to search for.
#
# The agent registers its own real path (wherever this app is), merges one key
# and refuses to touch a config it cannot parse, so a member's other MCP
# servers are never disturbed. A Claude Code entry the member made by hand is
# repointed here too. Never fatal -- Claude not being installed is normal.
AGENT_BIN="${APP_DIR}/Contents/MacOS/TelescopeNetNode"
HAS_ASSISTANT=0
if [ -d "/Applications/Claude.app" ] || [ -d "${USER_HOME}/Applications/Claude.app" ]; then
    HAS_ASSISTANT=1
fi
MCP_REGISTERED=0
if as_user "${AGENT_BIN}" --register-mcp --data-dir "${DATA_DIR}"; then
    MCP_REGISTERED=1
else
    echo "NOTE: could not register the MCP server automatically."
    echo "      The telescope still works; AI control needs manual setup."
fi

# ── Star catalog ─────────────────────────────────────────────────────────────
# Into ~/Library/Application Support/TelescopeNet/astap: no password. Never
# fatal: connect_my_telescope retries it.
as_user "${AGENT_BIN}" --install-star-catalog || \
    echo "NOTE: the star catalog was not installed; it will be offered later."

# ── Prevent idle sleep ─────────────────────────────────────────────────────────
# The agent keeps the Mac awake itself while it runs (caffeinate, see
# sleep_prevention.py), so this is only a belt-and-braces extra when the
# installer happens to run as root.
if [ "${AS_ROOT}" -eq 1 ]; then
    pmset -c sleep 0 2>/dev/null || true
    pmset -c disksleep 0 2>/dev/null || true
fi

# ── Install and start the LaunchAgent, in the user's GUI session ──────────────
if [ ! -f "${PLIST_SRC}" ]; then
    echo "ERROR: launchd plist missing at ${PLIST_SRC}"
    exit 1
fi

# Substitute the real home directory and app location into the plist template,
# then install it owned by the member (launchd requires this for a LaunchAgent).
sed_escape() { printf '%s' "$1" | sed 's/[&|\]/\\&/g'; }
HOME_ESCAPED="$(sed_escape "${USER_HOME}")"
APP_ESCAPED="$(sed_escape "${APP_DIR}")"
sed -e "s|__HOME__|${HOME_ESCAPED}|g" -e "s|__APP__|${APP_ESCAPED}|g" "${PLIST_SRC}" \
    | as_user tee "${PLIST_DEST}" >/dev/null
as_user chmod 644 "${PLIST_DEST}"

# Load and start as the member (prefer modern bootstrap; fall back to load)
if user_launchctl bootstrap "gui/${INSTALL_UID}" "${PLIST_DEST}" 2>/dev/null; then
    user_launchctl enable "gui/${INSTALL_UID}/com.telescopenet.nodeagent" 2>/dev/null || true
    user_launchctl kickstart -k "gui/${INSTALL_UID}/com.telescopenet.nodeagent" 2>/dev/null || true
else
    as_user launchctl load -w "${PLIST_DEST}"
fi
echo "Service installed and started: com.telescopenet.nodeagent (as ${INSTALL_USER})"

# ── Open the UI for the logged-in desktop user ────────────────────────────────
DASHBOARD_URL="http://localhost:5173"
# Wait for the agent to bind its port, and remember whether it ever did. A
# first run pays Gatekeeper verification and a one-off unpack before any of
# our code executes, so ten seconds is not enough.
AGENT_READY=0
for _ in $(seq 1 60); do
    if /usr/bin/curl -fsS "${DASHBOARD_URL}/api/status" >/dev/null 2>&1; then
        AGENT_READY=1
        break
    fi
    sleep 1
done
if [ "${AGENT_READY}" -eq 0 ]; then
    echo "NOTE: the node software has not answered yet. It may still be"
    echo "      starting; give it a minute before asking your AI assistant."
fi

# ── Setup assistant ──────────────────────────────────────────────────────────
# Opened only on a computer that is not set up yet; an update has nothing to
# ask. It moves itself to the Trash when finished.
SETUP_APP="${APP_ROOT}/Telescope Net Setup.app"
SETUP_OPENED=0
if [ -d "${SETUP_APP}" ]; then
    if [ -f "${USER_HOME}/.telescopenet/mcp_session" ]; then
        rm -rf "${SETUP_APP}"
    else
        if [ "${AS_ROOT}" -eq 1 ]; then
            chown -R "${INSTALL_USER}:staff" "${SETUP_APP}"
            if launchctl asuser "${INSTALL_UID}" sudo -u "${INSTALL_USER}" -H \
                    /usr/bin/open "${SETUP_APP}"; then
                SETUP_OPENED=1
            fi
        elif /usr/bin/open "${SETUP_APP}"; then
            SETUP_OPENED=1
        fi
    fi
fi
if [ "${SETUP_OPENED}" -eq 1 ]; then
    echo "Telescope Net Setup is open and will take you through the rest."
fi

# ── Unwrap a Gatekeeper ".localized" quarantine rename ─────────────────────────
# Kept for upgrades from installs that shipped the desktop app: an unsigned
# payload could be renamed to "<name>.localized" with the real app nested one
# level inside. Self-heal that so members never have to do it by hand.
LOCALIZED_WRAPPER="${DESKTOP_APP%.app}.localized"
if [ ! -d "${DESKTOP_APP}" ] && [ -d "${LOCALIZED_WRAPPER}/$(basename "${DESKTOP_APP}")" ]; then
    echo "Found Gatekeeper-renamed app at ${LOCALIZED_WRAPPER}; unwrapping..."
    mv "${LOCALIZED_WRAPPER}/$(basename "${DESKTOP_APP}")" "${DESKTOP_APP}"
    rm -rf "${LOCALIZED_WRAPPER}"
fi

echo ""
echo "Installation complete!"
echo ""
# Nothing else in the product mentions this, so if it is not said here a member
# has no way of discovering that their telescope can be driven by asking.
if [ "${MCP_REGISTERED}" = "1" ]; then
    if [ "${HAS_ASSISTANT}" -eq 1 ]; then
        echo "Quit and reopen Claude Desktop, then say: connect my telescope"
        echo "(It only notices new tools when it starts.)"
    else
        echo "Install Claude Desktop from https://claude.ai/download, open it,"
        echo "and say: connect my telescope"
        echo "Your telescope is already configured inside it."
    fi
    if [ -f "${USER_HOME}/.codex/config.toml" ] && \
            grep -q 'mcp_servers.telescope-net' "${USER_HOME}/.codex/config.toml"; then
        echo "Using ChatGPT desktop instead? Quit and reopen it."
    fi
    echo ""
fi
echo "Say to Claude Desktop or ChatGPT:  connect my telescope"
echo "Dashboard:   ${DASHBOARD_URL}"
echo "App:         ${APP_DIR}"
echo "Service:     com.telescopenet.nodeagent (gui/${INSTALL_UID})"
echo "Logs:        ${LOG_DIR}/node_agent.log"
echo ""
echo "To stop / uninstall later (no password needed):"
echo "  launchctl bootout gui/${INSTALL_UID} ${PLIST_DEST}"
echo "  rm -f ${PLIST_DEST}"
echo "  rm -rf \"${APP_DIR}\" \"${DESKTOP_APP}\""
echo ""
