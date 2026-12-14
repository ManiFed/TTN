#!/bin/bash
# Uninstall The Telescope Net Node Agent from macOS.
#
# Usage (as the member, no password):   bash build/macos/uninstall.sh
#
# Current installs live entirely in your own home folder
# (~/Applications/TelescopeNetNode.app and a LaunchAgent in
# ~/Library/LaunchAgents), so removing them needs no administrator password.
# Leftovers from older system-wide installs (/Applications copies owned by
# root, or a pre-2026-07 LaunchDaemon) can only be removed by an
# administrator; this script names them and, when run with sudo, removes them.

set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    AS_ROOT=1
    MEMBER="$(stat -f %Su /dev/console 2>/dev/null || true)"
else
    AS_ROOT=0
    MEMBER="$(id -un)"
fi

as_member() {
    if [ "${AS_ROOT}" -eq 1 ]; then
        sudo -u "${MEMBER}" -H "$@"
    else
        "$@"
    fi
}

echo "Stopping service and processes..."

if [ -n "${MEMBER}" ] && [ "${MEMBER}" != "root" ] && [ "${MEMBER}" != "loginwindow" ]; then
    MEMBER_UID="$(id -u "${MEMBER}" 2>/dev/null || true)"
    MEMBER_HOME="$(dscl . -read /Users/"${MEMBER}" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
    MEMBER_HOME="${MEMBER_HOME:-$HOME}"
    AGENT_PLIST="${MEMBER_HOME}/Library/LaunchAgents/com.telescopenet.nodeagent.plist"
    if [ -n "${MEMBER_UID}" ] && [ -f "${AGENT_PLIST}" ]; then
        if [ "${AS_ROOT}" -eq 1 ]; then
            launchctl asuser "${MEMBER_UID}" launchctl bootout "gui/${MEMBER_UID}" "${AGENT_PLIST}" 2>/dev/null || true
        else
            launchctl bootout "gui/${MEMBER_UID}" "${AGENT_PLIST}" 2>/dev/null || true
        fi
        rm -f "${AGENT_PLIST}"
    fi

    # Deregister from Claude Desktop, or the member is left with a tool entry
    # pointing at a binary that no longer exists. Removes only our own key.
    for app in "${MEMBER_HOME}/Applications/TelescopeNetNode.app" "/Applications/TelescopeNetNode.app"; do
        if [ -x "${app}/Contents/MacOS/TelescopeNetNode" ]; then
            as_member "${app}/Contents/MacOS/TelescopeNetNode" --deregister-mcp 2>/dev/null || true
            break
        fi
    done

    as_member killall TelescopeNetNode 2>/dev/null || true
    sleep 1
    as_member killall -9 TelescopeNetNode 2>/dev/null || true

    echo "Removing applications from ${MEMBER_HOME}/Applications..."
    rm -rf "${MEMBER_HOME}/Applications/TelescopeNetNode.app" \
           "${MEMBER_HOME}/Applications/TelescopeNet.app" \
           "${MEMBER_HOME}/Applications/Telescope Net Setup.app"
fi

LEFT=()
for old in "/Applications/TelescopeNetNode.app" "/Applications/TelescopeNet.app" \
        "/Applications/Telescope Net Setup.app"; do
    if [ -e "${old}" ]; then
        rm -rf "${old}" 2>/dev/null || true
        [ -e "${old}" ] && LEFT+=("${old}")
    fi
done

# Older installs: a root LaunchDaemon.
DAEMON_PLIST="/Library/LaunchDaemons/com.telescopenet.nodeagent.plist"
if [ -f "${DAEMON_PLIST}" ]; then
    if [ "${AS_ROOT}" -eq 1 ]; then
        launchctl bootout system "${DAEMON_PLIST}" 2>/dev/null || true
        launchctl unload "${DAEMON_PLIST}" 2>/dev/null || true
        rm -f "${DAEMON_PLIST}"
    else
        LEFT+=("${DAEMON_PLIST}")
    fi
fi

pkgutil --forget org.telescopenet.nodeagent 2>/dev/null || true

echo ""
echo "Removed service + apps."
if [ "${#LEFT[@]}" -gt 0 ]; then
    echo "Left behind from an older system-wide install (needs an administrator):"
    printf '  %s\n' "${LEFT[@]}"
    echo "Drag them to the Trash, or run:  sudo bash $0"
fi
echo "Optional (your config/logs) — delete manually if desired:"
echo "  rm -rf \"\$HOME/Library/Application Support/TelescopeNet\""
echo "  rm -rf \"\$HOME/Library/Logs/TelescopeNet\""
echo ""
