#!/usr/bin/env bash
set -euo pipefail

# Installs the dedicated Muta GDM Wayland session (isolated from stock GNOME session)
# and ~/.config/xdg-desktop-portal/Muta-portals.conf.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

MUTTER_LIBDIR="$(find "$PREFIX/lib" "$PREFIX/lib64" -maxdepth 2 -type d -name 'mutter-*' 2>/dev/null | head -n1 || true)"
if [[ -n "$MUTTER_LIBDIR" ]]; then
  LIBDIR="$(dirname "$MUTTER_LIBDIR")"
else
  LIBDIR="$PREFIX/lib"
  MUTTER_LIBDIR="$LIBDIR"
fi

if [[ -f /usr/share/gnome-session/sessions/ubuntu.session ]]; then
  SESSION_NAME="ubuntu"
  DESKTOP_NAMES="Muta:ubuntu:GNOME"
  SHELL_MODE="ubuntu"
else
  SESSION_NAME="gnome"
  DESKTOP_NAMES="Muta:GNOME"
  SHELL_MODE=""
fi

echo "=== Installing Muta dedicated session launcher into $PREFIX/bin/muta-session ==="
cat > "$PREFIX/bin/muta-session" <<EOF
#!/usr/bin/env bash
export MUTA_PREFIX="$PREFIX"
export PATH="$ROOT_DIR/.venv/bin:$PREFIX/bin:\$PATH"
export LD_LIBRARY_PATH="$LIBDIR:$MUTTER_LIBDIR\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$MUTTER_LIBDIR:$LIBDIR/girepository-1.0\${GI_TYPELIB_PATH:+:\$GI_TYPELIB_PATH}"
export XDG_DATA_DIRS="$PREFIX/share:\${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export XDG_CURRENT_DESKTOP="$DESKTOP_NAMES"
${SHELL_MODE:+export GNOME_SHELL_SESSION_MODE="$SHELL_MODE"}
export ACCESSIBILITY_ENABLED=1
export GNOME_ACCESSIBILITY=1

env -u LD_PRELOAD "$ROOT_DIR/.venv/bin/muta-daemon" &
if [[ -f "$LIBDIR/libmuta-gir-redirect.so" ]]; then
  export LD_PRELOAD="$LIBDIR/libmuta-gir-redirect.so\${LD_PRELOAD:+:\$LD_PRELOAD}"
fi
exec gnome-session --session=$SESSION_NAME
EOF
chmod +x "$PREFIX/bin/muta-session"

echo "=== Installing session-isolated ~/.config/xdg-desktop-portal/Muta-portals.conf ==="
mkdir -p "$HOME/.config/xdg-desktop-portal"
cat > "$HOME/.config/xdg-desktop-portal/Muta-portals.conf" <<'EOF'
[preferred]
default=gnome;gtk
org.freedesktop.impl.portal.FileChooser=muta;gnome;gtk
EOF

echo "=== Optional GDM desktop entry (requires sudo to install globally) ==="
echo "To add 'Muta AI Desktop' to GDM login screen, run:"
echo "  sudo tee /usr/share/wayland-sessions/muta.desktop <<'DESKTOP'"
echo "[Desktop Entry]"
echo "Name=Muta AI Desktop (Wayland)"
echo "Comment=Human + AI collaborative GNOME/Mutter desktop"
echo "Exec=$PREFIX/bin/muta-session"
echo "Type=Application"
echo "DesktopNames=Muta;GNOME"
echo "DESKTOP"
