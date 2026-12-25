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

ACTION="${1:-all}"

if [[ ! -d "$BUILD_DIR" ]]; then
  echo "=== Meson setup (prefix=$PREFIX) ==="
  meson setup "$BUILD_DIR" "$MUTTER_DIR" \
    --prefix="$PREFIX" \
    --buildtype=debugoptimized \
    -Ddevkit=enabled \
    -Dudev_dir="$PREFIX/lib/udev" \
    -Dbash_completion=false \
    -Dtests=disabled \
    -Dprofiler=false \
    -Ddocs=false \
    -Dinstalled_tests=false
else
  echo "=== Reconfiguring existing builddir ==="
  meson configure "$BUILD_DIR" \
    --prefix="$PREFIX" \
    -Ddevkit=enabled \
    -Dudev_dir="$PREFIX/lib/udev" \
    -Dbash_completion=false
fi

if [[ "$ACTION" == "setup" ]]; then
  exit 0
fi

if [[ "$ACTION" == "all" || "$ACTION" == "compile" ]]; then
  echo "=== Compiling Mutter ==="
  meson compile -C "$BUILD_DIR"
  echo "=== Compiling libmuta-gir-redirect.so ==="
  gcc -shared -fPIC -O2 -Wall -Wextra \
    -o "$BUILD_DIR/libmuta-gir-redirect.so" \
    "$ROOT_DIR/scripts/muta-gir-redirect.c" -ldl
fi

if [[ "$ACTION" == "all" || "$ACTION" == "install" ]]; then
  echo "=== Installing Mutter to $PREFIX ==="
  meson install -C "$BUILD_DIR"
  if [[ -f "$BUILD_DIR/libmuta-gir-redirect.so" ]]; then
    install -m 755 "$BUILD_DIR/libmuta-gir-redirect.so" "$PREFIX/lib/x86_64-linux-gnu/libmuta-gir-redirect.so"
  fi
  echo "=== Done ==="
  ls -la "$PREFIX/lib/x86_64-linux-gnu/mutter-18/" 2>/dev/null || ls -la "$PREFIX/lib/"
fi
