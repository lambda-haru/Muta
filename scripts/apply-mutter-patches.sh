#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MUTTER_DIR="$ROOT_DIR/mutter"
PATCH_DIR="$ROOT_DIR/patches/mutter"

ACTION="${1:-apply}"

case "$ACTION" in
  export)
    echo "Exporting Muta Layer 1 overlay files and minimal hook patch..."
    rm -rf "$PATCH_DIR/overlay"
    mkdir -p "$PATCH_DIR/overlay/src/ai" "$PATCH_DIR/overlay/src/meta"
    cp "$MUTTER_DIR/src/ai/"* "$PATCH_DIR/overlay/src/ai/"
    cp "$MUTTER_DIR/src/meta/meta-ai-seat-manager.h" "$PATCH_DIR/overlay/src/meta/"
    git -C "$MUTTER_DIR" diff > "$PATCH_DIR/0001-muta-core-hooks.patch"
    echo "Exported:"
    ls -la "$PATCH_DIR" "$PATCH_DIR/overlay/src/ai" "$PATCH_DIR/overlay/src/meta"
    ;;
  apply)
    echo "Applying Muta Layer 1 overlay files and minimal hook patch..."
    mkdir -p "$MUTTER_DIR/src/ai"
    cp "$PATCH_DIR/overlay/src/ai/"* "$MUTTER_DIR/src/ai/"
    cp "$PATCH_DIR/overlay/src/meta/meta-ai-seat-manager.h" "$MUTTER_DIR/src/meta/"
    if git -C "$MUTTER_DIR" apply --check "$PATCH_DIR/0001-muta-core-hooks.patch" 2>/dev/null; then
      git -C "$MUTTER_DIR" apply "$PATCH_DIR/0001-muta-core-hooks.patch"
      echo "Applied 0001-muta-core-hooks.patch cleanly."
    else
      echo "Patch already applied or conflicts detected; check git -C mutter status."
    fi
    ;;
  *)
    echo "Usage: $0 [apply|export]"
    exit 1
    ;;
esac
