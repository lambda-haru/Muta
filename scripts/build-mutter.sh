#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MUTTER_DIR="$ROOT_DIR/mutter"
BUILD_DIR="$MUTTER_DIR/builddir"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

if [[ ! -f "$MUTTER_DIR/meson.build" ]]; then
  echo "Error: $MUTTER_DIR/meson.build が見つかりません。"
  echo "先に git submodule update --init --recursive で mutter ソースを取得してください。"
  exit 1
fi

if [[ ! -d "$BUILD_DIR" ]]; then
  echo "=== Meson setup (prefix=$PREFIX) ==="
  meson setup "$BUILD_DIR" "$MUTTER_DIR" \
    --prefix="$PREFIX" \
    --buildtype=debugoptimized \
    -Dtests=disabled \
    -Dprofiler=false \
    -Ddocs=false \
    -Dinstalled_tests=false
else
  echo "=== Reconfiguring existing builddir ==="
  meson configure "$BUILD_DIR" --prefix="$PREFIX"
fi

echo "=== Compiling Mutter ==="
meson compile -C "$BUILD_DIR"

echo "=== Installing Mutter to $PREFIX ==="
meson install -C "$BUILD_DIR"

echo "=== Done ==="
ls -la "$PREFIX/lib/x86_64-linux-gnu/mutter-18/" 2>/dev/null || ls -la "$PREFIX/lib/"
