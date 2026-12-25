#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-mutter}"
PREFIX="${MUTA_PREFIX:-/opt/muta}"
LIBDIR="$PREFIX/lib/x86_64-linux-gnu"
MUTTER_LIBDIR="$LIBDIR/mutter-18"

export MUTA_PREFIX="$PREFIX"
export PATH="$PREFIX/bin:$PATH"
export LD_LIBRARY_PATH="$LIBDIR:$MUTTER_LIBDIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$MUTTER_LIBDIR:$LIBDIR/girepository-1.0${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
export XDG_DATA_DIRS="$PREFIX/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export XDG_CURRENT_DESKTOP="Muta:GNOME"
export ACCESSIBILITY_ENABLED=1
export GNOME_ACCESSIBILITY=1
export MUTA_DEVKIT=1

GIR_REDIRECT_SO="$LIBDIR/libmuta-gir-redirect.so"

case "$MODE" in
  mutter)
    echo "Starting Muta Mutter (--wayland --devkit) from $PREFIX ..."
    exec dbus-run-session -- "$PREFIX/bin/mutter" --wayland --devkit
    ;;
  gnome-shell)
    if [[ -f "$GIR_REDIRECT_SO" ]]; then
      export LD_PRELOAD="$GIR_REDIRECT_SO${LD_PRELOAD:+:$LD_PRELOAD}"
    fi
    echo "Starting GNOME Shell with Muta libmutter (--wayland --devkit) from $PREFIX ..."
    exec dbus-run-session -- gnome-shell --wayland --devkit
    ;;
  *)
    echo "Usage: $0 [mutter|gnome-shell]"
    exit 1
    ;;
esac
