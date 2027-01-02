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
  SUDO_CMD=()
  if [[ ! -d "$PREFIX" ]]; then
    if [[ "$PREFIX" == /opt/* || "$PREFIX" == /usr/* ]]; then
      sudo mkdir -p "$PREFIX"
    else
      mkdir -p "$PREFIX"
    fi
  fi
  if [[ ! -w "$PREFIX" || "$PREFIX" == /opt/* || "$PREFIX" == /usr/* ]]; then
    SUDO_CMD=(sudo)
  fi
  "${SUDO_CMD[@]}" meson install -C "$BUILD_DIR"
  MUTTER_LIBDIR="$(find "$PREFIX/lib" "$PREFIX/lib64" -maxdepth 2 -type d -name 'mutter-*' 2>/dev/null | head -n1 || true)"
  LIBDIR="${MUTTER_LIBDIR:+$(dirname "$MUTTER_LIBDIR")}"
  LIBDIR="${LIBDIR:-$PREFIX/lib}"
  if [[ -f "$BUILD_DIR/libmuta-gir-redirect.so" ]]; then
    "${SUDO_CMD[@]}" install -m 755 "$BUILD_DIR/libmuta-gir-redirect.so" "$LIBDIR/libmuta-gir-redirect.so"
  fi
  if [[ ${#SUDO_CMD[@]} -gt 0 ]]; then
    sudo chown -R root:root "$PREFIX"
    sudo chmod -R go-w "$PREFIX"
  fi
  echo "=== Done ==="
  ls -la "${MUTTER_LIBDIR:-$LIBDIR}" 2>/dev/null || true
fi
