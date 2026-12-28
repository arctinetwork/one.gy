#!/bin/bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
sdk=${IOS_SDK:-$(xcrun --sdk iphoneos --show-sdk-path)}
export SDKROOT="$sdk"
out=$PWD/OneStorage-v2.ipa
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app="$work/Payload/OneStorage.app"
mkdir -p "$app"
target=arm64-apple-ios16.0
xcrun swiftc -sdk "$sdk" -target "$target" -swift-version 5 -whole-module-optimization -O \
  -module-name OneStorage -import-objc-header "$src/Sources.h" -emit-objc-header-path "$work/Backup.h" \
  -emit-object "$src/"{Enrollment,Seal,Transfer,BackupQueue,PhotoWork,BackupController,BackupSettings}.swift -o "$work/Backup.o"
for unit in main Sources; do
  xcrun clang -target "$target" -isysroot "$sdk" -fobjc-arc -Os -Wall -Werror -I"$work" \
    -c "$src/$unit.m" -o "$work/$unit.o"
done
xcrun swiftc -sdk "$sdk" -target "$target" -framework Foundation -framework UIKit -framework CoreGraphics \
  -framework Photos -framework WebKit -framework UniformTypeIdentifiers -framework BackgroundTasks -lsqlite3 \
  "$work/main.o" "$work/Sources.o" "$work/Backup.o" -o "$app/OneStorage"
cp "$src/Info.plist" "$src/Backup.js" "$src"/Icon*.png "$app/"
plutil -lint "$app/Info.plist"
codesign -fs - --timestamp=none "$app"
codesign --verify --strict --verbose "$app"
(cd "$work" && zip -qr OneStorage.ipa Payload)
unzip -tq "$work/OneStorage.ipa"
mv "$work/OneStorage.ipa" "$out"
shasum -a 256 "$out"
