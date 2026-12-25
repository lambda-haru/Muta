#!/usr/bin/env bash
set -euo pipefail

# Installs the dedicated Muta GDM Wayland session (isolated from stock Ubuntu session)
# and ~/.config/xdg-desktop-portal/Muta-portals.conf.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

echo "=== Installing Muta dedicated session launcher into $PREFIX/bin/muta-session ==="
cat > "$PREFIX/bin/muta-session" <<EOF
#!/usr/bin/env bash
export MUTA_PREFIX="$PREFIX"
export PATH="$PREFIX/bin:\$PATH"
export LD_LIBRARY_PATH="$PREFIX/lib/x86_64-linux-gnu:$PREFIX/lib/x86_64-linux-gnu/mutter-18\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$PREFIX/lib/x86_64-linux-gnu/mutter-18:$PREFIX/lib/x86_64-linux-gnu/girepository-1.0\${GI_TYPELIB_PATH:+:\$GI_TYPELIB_PATH}"
export XDG_DATA_DIRS="$PREFIX/share:\${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export XDG_CURRENT_DESKTOP="Muta:ubuntu:GNOME"
export GNOME_SHELL_SESSION_MODE="ubuntu"
export ACCESSIBILITY_ENABLED=1
export GNOME_ACCESSIBILITY=1

env -u LD_PRELOAD "$ROOT_DIR/.venv/bin/muta-daemon" &
export LD_PRELOAD="$PREFIX/lib/x86_64-linux-gnu/libmuta-gir-redirect.so\${LD_PRELOAD:+:\$LD_PRELOAD}"
exec gnome-session --session=ubuntu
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
