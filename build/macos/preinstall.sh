#!/bin/bash
# The Telescope Net Node Agent — macOS preinstall script
#
# Called by the macOS .pkg installer BEFORE the payload is copied. Current
# packages install per user (into ~/Applications, see postinstall.sh), so this
# runs as the member and needs no administrator password. It still works when
# run as root by an older system-wide package. (pkgbuild requires this file to
# be staged as "preinstall" with no extension — see build_dmg.sh.)
#
# Why this exists: macOS's package installer compares each payload file
# against whatever's already on disk and can skip writing files it decides
# don't need updating. In practice this let an app bundle survive completely
# untouched across multiple real-world reinstalls -- a member reinstalled
# three times in one night and kept running a build from days earlier,
# silently, with no error. Force-removing the bundles at the install
# destination here (before the payload step even starts) guarantees a clean
# overwrite every single install. Explicitly scoped to just these paths --
# never a general rm.

set -e

echo "=== The Telescope Net — preinstall ==="

if [ "$(id -u)" -eq 0 ]; then
    INSTALL_USER="$(stat -f %Su /dev/console 2>/dev/null || true)"
else
    INSTALL_USER="$(id -un)"
fi

# Stop anything currently running before removing its files, so the app
# isn't deleted out from under a live process mid-write.
if [ -n "${INSTALL_USER}" ] && [ "${INSTALL_USER}" != "root" ] && [ "${INSTALL_USER}" != "loginwindow" ]; then
    if [ "$(id -u)" -eq 0 ]; then
        sudo -u "${INSTALL_USER}" killall TelescopeNetNode 2>/dev/null || true
        sudo -u "${INSTALL_USER}" killall "The Telescope Net" 2>/dev/null || true
        sudo -u "${INSTALL_USER}" killall TelescopeNet 2>/dev/null || true
    else
        killall TelescopeNetNode 2>/dev/null || true
        killall "The Telescope Net" 2>/dev/null || true
        killall TelescopeNet 2>/dev/null || true
    fi
fi

# $2 is the install destination: the member's home folder for a per-user
# install, "/" for an old system-wide one.
APP_ROOT="${2%/}/Applications"
APP_DIR="${APP_ROOT}/TelescopeNetNode.app"
DESKTOP_APP="${APP_ROOT}/TelescopeNet.app"

rm -rf "${APP_ROOT}/Telescope Net Setup.app"
if [ -d "${APP_DIR}" ]; then
    echo "Removing existing ${APP_DIR} for a clean overwrite"
    rm -rf "${APP_DIR}"
fi
if [ -d "${DESKTOP_APP}" ]; then
    echo "Removing existing ${DESKTOP_APP} for a clean overwrite"
    rm -rf "${DESKTOP_APP}"
fi

# Clear out any Gatekeeper ".localized" quarantine-rename wrapper left behind
# by a previous unsigned/unnotarized install (see postinstall.sh) so it can't
# confuse this install's payload copy.
LOCALIZED_WRAPPER="${DESKTOP_APP%.app}.localized"
if [ -d "${LOCALIZED_WRAPPER}" ]; then
    echo "Removing stale ${LOCALIZED_WRAPPER} from a previous install"
    rm -rf "${LOCALIZED_WRAPPER}"
fi

exit 0
