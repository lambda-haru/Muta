#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXT_SRC="$ROOT_DIR/shell-extension/dist"
EXT_UUID="muta@muta.local"
EXT_DEST="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"

cd "$ROOT_DIR/shell-extension"
npm run build

mkdir -p "$(dirname "$EXT_DEST")"
rm -rf "$EXT_DEST"
ln -s "$EXT_SRC" "$EXT_DEST"

echo "Installed $EXT_UUID -> $EXT_DEST"
echo "Inside --devkit session, enable with: gnome-extensions enable $EXT_UUID"
