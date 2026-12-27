#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-mutter}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

# Dynamically detect installed libdir and mutter-<api> directory across architectures/distros
MUTTER_LIBDIR="$(find "$PREFIX/lib" "$PREFIX/lib64" -maxdepth 2 -type d -name 'mutter-*' 2>/dev/null | head -n1 || true)"
if [[ -n "$MUTTER_LIBDIR" ]]; then
  LIBDIR="$(dirname "$MUTTER_LIBDIR")"
else
  LIBDIR="$PREFIX/lib"
  MUTTER_LIBDIR="$LIBDIR"
fi

export MUTA_PREFIX="$PREFIX"
export PATH="$ROOT_DIR/.venv/bin:$PREFIX/bin:$PATH"
export LD_LIBRARY_PATH="$LIBDIR:$MUTTER_LIBDIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$MUTTER_LIBDIR:$LIBDIR/girepository-1.0${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
export XDG_DATA_DIRS="$PREFIX/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
BASE_DESKTOP="${XDG_CURRENT_DESKTOP:-GNOME}"
case ":$BASE_DESKTOP:" in
  *:Muta:*) export XDG_CURRENT_DESKTOP="$BASE_DESKTOP" ;;
  *) export XDG_CURRENT_DESKTOP="Muta:$BASE_DESKTOP" ;;
esac
if [[ -z "${GNOME_SHELL_SESSION_MODE:-}" && -f /usr/share/gnome-shell/modes/ubuntu.json && "$BASE_DESKTOP" == *ubuntu* ]]; then
  export GNOME_SHELL_SESSION_MODE="ubuntu"
fi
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
  full)
    RUNTIME_BASE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    if [[ ! -d "$RUNTIME_BASE" || ! -w "$RUNTIME_BASE" ]]; then
      RUNTIME_BASE="$(mktemp -d -t muta-devkit-XXXXXX)"
      chmod 700 "$RUNTIME_BASE"
    fi
    DEVKIT_CFG="$RUNTIME_BASE/muta-devkit-config"
    mkdir -p -m 700 "$DEVKIT_CFG"
    chmod 700 "$DEVKIT_CFG"
    mkdir -p -m 700 "$DEVKIT_CFG/glib-2.0/settings"
    # Preserve host XDG user-dirs so desktop/file-manager paths match the user's real session
    cp -f "$HOME/.config/user-dirs.dirs" "$DEVKIT_CFG/user-dirs.dirs" 2>/dev/null || true
    cp -f "$HOME/.config/user-dirs.locale" "$DEVKIT_CFG/user-dirs.locale" 2>/dev/null || true

    # Mirror the host session's actual appearance and enabled GNOME Shell extensions dynamically
    PIC_URI="$(gsettings get org.gnome.desktop.background picture-uri 2>/dev/null || true)"
    PIC_URI_DARK="$(gsettings get org.gnome.desktop.background picture-uri-dark 2>/dev/null || true)"
    COLOR_SCHEME="$(gsettings get org.gnome.desktop.interface color-scheme 2>/dev/null || true)"
    GTK_THEME="$(gsettings get org.gnome.desktop.interface gtk-theme 2>/dev/null || true)"
    ICON_THEME="$(gsettings get org.gnome.desktop.interface icon-theme 2>/dev/null || true)"
    HOST_EXTS="$(gsettings get org.gnome.shell enabled-extensions 2>/dev/null || echo '[]')"
    ENABLED_EXTS="$(python3 -c '
import ast, sys
raw = sys.argv[1].strip()
if raw.startswith("@as "):
    raw = raw[4:].strip()
try:
    exts = list(ast.literal_eval(raw))
except Exception:
    exts = []
if "muta@muta.local" not in exts:
    exts.append("muta@muta.local")
print(repr(exts))
' "$HOST_EXTS" 2>/dev/null || echo "['muta@muta.local']")"

    KEYFILE="$DEVKIT_CFG/glib-2.0/settings/keyfile"
    {
      echo "[org/gnome/desktop/background]"
      [[ -n "$PIC_URI" ]] && echo "picture-uri=$PIC_URI"
      [[ -n "$PIC_URI_DARK" ]] && echo "picture-uri-dark=$PIC_URI_DARK"
      echo ""
      echo "[org/gnome/desktop/interface]"
      [[ -n "$COLOR_SCHEME" ]] && echo "color-scheme=$COLOR_SCHEME"
      [[ -n "$GTK_THEME" ]] && echo "gtk-theme=$GTK_THEME"
      [[ -n "$ICON_THEME" ]] && echo "icon-theme=$ICON_THEME"
      echo "toolkit-accessibility=true"
      echo ""
      echo "[org/gnome/shell]"
      echo "disable-user-extensions=false"
      echo "enabled-extensions=$ENABLED_EXTS"
    } > "$KEYFILE"

    export GSETTINGS_BACKEND="keyfile"
    export XDG_CONFIG_HOME="$DEVKIT_CFG"
    echo "Starting Muta full devkit stack (muta-daemon + GNOME Shell with muta@muta.local)..."
    exec dbus-run-session -- bash -c '
      set -e
      ROOT_DIR="'"$ROOT_DIR"'"
      GIR_REDIRECT_SO="'"$GIR_REDIRECT_SO"'"
      DEVKIT_CFG="'"$DEVKIT_CFG"'"
      (umask 077 && printf "export DBUS_SESSION_BUS_ADDRESS=%q\n" "$DBUS_SESSION_BUS_ADDRESS" > "$DEVKIT_CFG/dbus.env")
      # Run muta-daemon WITHOUT LD_PRELOAD so child processes / bwrap stay clean
      env -u LD_PRELOAD "$ROOT_DIR/.venv/bin/muta-daemon" --policy "$HOME/.config/muta/policy.toml" &
      DAEMON_PID=$!
      trap "kill $DAEMON_PID 2>/dev/null || true" EXIT
      sleep 0.3
      if [[ -f "$GIR_REDIRECT_SO" ]]; then
        export LD_PRELOAD="$GIR_REDIRECT_SO${LD_PRELOAD:+:$LD_PRELOAD}"
      fi
      gnome-shell --wayland --devkit
    '
    ;;
  *)
    echo "Usage: $0 [mutter|gnome-shell|full]"
    exit 1
    ;;
esac
