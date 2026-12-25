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

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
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
  full)
    if [[ -f "$GIR_REDIRECT_SO" ]]; then
      export LD_PRELOAD="$GIR_REDIRECT_SO${LD_PRELOAD:+:$LD_PRELOAD}"
    fi
    DEVKIT_CFG="/tmp/muta-devkit-config"
    mkdir -p "$DEVKIT_CFG/glib-2.0/settings"
    # Pre-seed isolated keyfile GSettings so muta@muta.local loads at boot without touching main dconf
    cat > "$DEVKIT_CFG/glib-2.0/settings/keyfile" <<'EOF'
[org/gnome/shell]
disable-user-extensions=false
enabled-extensions=['muta@muta.local']
EOF
    export GSETTINGS_BACKEND="keyfile"
    export XDG_CONFIG_HOME="$DEVKIT_CFG"
    echo "Starting Muta full devkit stack (muta-daemon + GNOME Shell with muta@muta.local)..."
    exec dbus-run-session -- bash -c '
      set -e
      ROOT_DIR="'"$ROOT_DIR"'"
      "$ROOT_DIR/.venv/bin/muta-daemon" --policy "$HOME/.config/muta/policy.toml" &
      DAEMON_PID=$!
      trap "kill $DAEMON_PID 2>/dev/null || true" EXIT
      sleep 0.3
      gnome-shell --wayland --devkit
    '
    ;;
  *)
    echo "Usage: $0 [mutter|gnome-shell|full]"
    exit 1
    ;;
esac
