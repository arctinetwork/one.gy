#!/bin/bash
# Run from the output directory as the Mac's signed-in user, not root.
set -euo pipefail
app='One Storage Photos.app'
dest="$HOME/Applications/$app"
agent="$HOME/Library/LaunchAgents/gy.one.photos.plist"
if [[ $(id -u) == 0 || -e "$dest" || -e "$agent" ]]; then
    echo 'Requires a fresh install by the signed-in user.' >&2
    exit 1
fi
codesign --verify --strict --deep "$app"
mkdir -p "$HOME/Applications" "$HOME/Library/LaunchAgents"
ditto "$app" "$dest"
codesign --verify --strict --deep "$dest"
plutil -create xml1 "$agent"
plutil -insert Label -string gy.one.photos "$agent"
plutil -insert ProgramArguments -array "$agent"
plutil -insert ProgramArguments.0 -string "$dest/Contents/MacOS/OneStoragePhotos" "$agent"
plutil -insert RunAtLoad -bool YES "$agent"
plutil -insert LimitLoadToSessionType -string Aqua "$agent"
plutil -lint "$agent"
launchctl bootstrap "gui/$(id -u)" "$agent"
