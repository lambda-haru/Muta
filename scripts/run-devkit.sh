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
export XDG_CURRENT_DESKTOP="Muta:ubuntu:GNOME"
export GNOME_SHELL_SESSION_MODE="ubuntu"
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
    DEVKIT_CFG="/tmp/muta-devkit-config"
    mkdir -p "$DEVKIT_CFG/glib-2.0/settings"
    # Preserve XDG user-dirs (e.g. ~/Desktop or ~/デスクトップ) so ding@rastersoft.com finds desktop files
    cp -f "$HOME/.config/user-dirs.dirs" "$DEVKIT_CFG/user-dirs.dirs" 2>/dev/null || true
    cp -f "$HOME/.config/user-dirs.locale" "$DEVKIT_CFG/user-dirs.locale" 2>/dev/null || true

    # Read host wallpaper & appearance so --devkit mirrors the user's real Ubuntu desktop
    PIC_URI="$(gsettings get org.gnome.desktop.background picture-uri 2>/dev/null || echo "'file:///usr/share/backgrounds/warty-final-ubuntu.png'")"
    PIC_URI_DARK="$(gsettings get org.gnome.desktop.background picture-uri-dark 2>/dev/null || echo "'file:///usr/share/backgrounds/ubuntu-wallpaper-d.png'")"
    COLOR_SCHEME="$(gsettings get org.gnome.desktop.interface color-scheme 2>/dev/null || echo "'default'")"
    GTK_THEME="$(gsettings get org.gnome.desktop.interface gtk-theme 2>/dev/null || echo "'Yaru'")"
    ICON_THEME="$(gsettings get org.gnome.desktop.interface icon-theme 2>/dev/null || echo "'Yaru'")"

    # Pre-seed isolated keyfile GSettings (Ubuntu desktop icons + dock + Muta extension)
    cat > "$DEVKIT_CFG/glib-2.0/settings/keyfile" <<EOF
[org/gnome/desktop/background]
picture-uri=$PIC_URI
picture-uri-dark=$PIC_URI_DARK

[org/gnome/desktop/interface]
color-scheme=$COLOR_SCHEME
gtk-theme=$GTK_THEME
icon-theme=$ICON_THEME
toolkit-accessibility=true

[org/gnome/shell]
disable-user-extensions=false
enabled-extensions=['ubuntu-dock@ubuntu.com', 'ding@rastersoft.com', 'ubuntu-appindicators@ubuntu.com', 'muta@muta.local']
EOF
    export GSETTINGS_BACKEND="keyfile"
    export XDG_CONFIG_HOME="$DEVKIT_CFG"
    echo "Starting Muta full devkit stack (muta-daemon + Ubuntu GNOME Shell with muta@muta.local)..."
    exec dbus-run-session -- bash -c '
      set -e
      ROOT_DIR="'"$ROOT_DIR"'"
      GIR_REDIRECT_SO="'"$GIR_REDIRECT_SO"'"
      printf "export DBUS_SESSION_BUS_ADDRESS=%q\n" "$DBUS_SESSION_BUS_ADDRESS" > /tmp/muta-devkit-config/dbus.env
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
