#!/bin/bash
# Build "Telescope Net Setup.app". Needs only the Xcode Command Line Tools.
#   build.sh <output.app> <version>
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT_APP="$1"
VERSION="$2"

rm -rf "${OUT_APP}"
mkdir -p "${OUT_APP}/Contents/MacOS"

# Universal where the toolchain can do it (full Xcode on CI). The Command Line
# Tools alone may lack the x86_64 libraries; then build for this Mac only.
BIN="${OUT_APP}/Contents/MacOS/TelescopeNetSetup"
compile() {
    swiftc -O -framework Cocoa -framework WebKit -target "$1-apple-macos11.0" \
        -o "$2" "${HERE}/main.swift"
}
TMP="$(mktemp -d)"
if compile arm64 "${TMP}/arm64" 2>/dev/null && compile x86_64 "${TMP}/x86_64" 2>/dev/null; then
    lipo -create "${TMP}/arm64" "${TMP}/x86_64" -output "${BIN}"
else
    echo "NOTE: building the setup assistant for $(uname -m) only."
    compile "$(uname -m)" "${BIN}"
fi
rm -rf "${TMP}"

cat > "${OUT_APP}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
    "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>org.telescopenet.setup</string>
    <key>CFBundleName</key><string>Telescope Net Setup</string>
    <key>CFBundleExecutable</key><string>TelescopeNetSetup</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>${VERSION}</string>
    <key>CFBundleShortVersionString</key><string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key><string>11.0</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSAppTransportSecurity</key>
    <dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
EOF
