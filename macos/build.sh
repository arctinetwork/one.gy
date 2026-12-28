#!/bin/bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
ios="$src/../ios"
app="$PWD/One Storage Photos.app"
if [[ ! ${ORIGIN_PIN:-} =~ ^[[:xdigit:]]{64}$ ]]; then
    echo 'Set ORIGIN_PIN to the SHA-256 fingerprint (hex without colons) of the private One Storage TLS certificate.' >&2
    exit 1
fi
if [[ -e "$app" ]]; then echo 'Build in a fresh directory.' >&2; exit 1; fi
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
xcrun swiftc -swift-version 5 -target arm64-apple-macos13 -O -warnings-as-errors \
    "$ios/"{Enrollment,Seal,Transfer,BackupQueue,PhotoWork}.swift \
    "$src/"{RelayAPI,RelayModel,RelayRun,PhotosMenu}.swift -o "$app/Contents/MacOS/OneStoragePhotos"
cp "$src/Info.plist" "$app/Contents/Info.plist"
cp "$ios/Backup.js" "$app/Contents/Resources/Backup.js"
plutil -insert OriginCertificateSHA256 -string "$ORIGIN_PIN" "$app/Contents/Info.plist"
plutil -lint "$app/Contents/Info.plist"
codesign --sign - --timestamp=none "$app"
codesign --verify --deep --strict --verbose "$app"
