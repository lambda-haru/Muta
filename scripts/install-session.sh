#!/usr/bin/env bash
set -euo pipefail

# Installs or removes the dedicated Muta AI Desktop GDM Wayland session,
# completely isolated from the stock Ubuntu/GNOME session via GNOME 50's
# systemd user session units (gnome-session@muta.target + org.gnome.Shell@muta.service).
#
# Usage:
#   ./scripts/install-session.sh              # Install user-level units + extension (no sudo)
#   sudo ./scripts/install-session.sh --system  # Install system-level GDM session files + wrapper
#   ./scripts/install-session.sh --uninstall    # Remove user-level units
#   sudo ./scripts/install-session.sh --uninstall-system  # Remove system-level GDM files

ACTION="${1:-user}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

MUTTER_LIBDIR="$(find "$PREFIX/lib" "$PREFIX/lib64" -maxdepth 2 -type d -name 'mutter-*' 2>/dev/null | head -n1 || true)"
if [[ -n "$MUTTER_LIBDIR" ]]; then
  LIBDIR="$(dirname "$MUTTER_LIBDIR")"
else
  LIBDIR="$PREFIX/lib"
  MUTTER_LIBDIR="$LIBDIR"
fi

if [[ -f /usr/share/gnome-shell/modes/ubuntu.json ]]; then
  DESKTOP_NAMES_SEMICOLON="Muta;ubuntu;GNOME"
  SHELL_MODE_ARGS="--mode=ubuntu"
else
  DESKTOP_NAMES_SEMICOLON="Muta;GNOME"
  SHELL_MODE_ARGS=""
fi

install_user() {
  if [[ "$EUID" -eq 0 ]]; then
    echo "Error: Run user-level install WITHOUT sudo (use --system with sudo for GDM files)." >&2
    exit 1
  fi

  local systemd_user="$HOME/.config/systemd/user"
  local dbus_services="$HOME/.local/share/dbus-1/services"
  mkdir -p \
    "$systemd_user/gnome-session@muta.target.d" \
    "$systemd_user/org.gnome.Shell@muta.service.d" \
    "$HOME/.config/xdg-desktop-portal" \
    "$dbus_services"

  echo "=== [1/4] Building and installing GNOME Shell extension (muta@muta.local) ==="
  "$ROOT_DIR/scripts/install-extension.sh"
  if command -v gsettings >/dev/null 2>&1; then
    gsettings set org.gnome.desktop.interface toolkit-accessibility true 2>/dev/null || true
    gsettings set org.gnome.shell disable-user-extensions false 2>/dev/null || true
    # Pre-register muta@muta.local in dconf so first login discovers & enables it immediately
    python3 - <<'PY' 2>/dev/null || true
import ast, subprocess

def get_list(key: str) -> list[str]:
    raw = subprocess.check_output(["gsettings", "get", "org.gnome.shell", key], text=True).strip()
    if raw.startswith("@as "):
        raw = raw[4:].strip()
    return list(ast.literal_eval(raw))

uuid = "muta@muta.local"
enabled = get_list("enabled-extensions")
if uuid not in enabled:
    enabled.append(uuid)
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", repr(enabled)], check=False)

disabled = get_list("disabled-extensions")
if uuid in disabled:
    disabled.remove(uuid)
    subprocess.run(["gsettings", "set", "org.gnome.shell", "disabled-extensions", repr(disabled)], check=False)
PY
  fi
  if command -v gnome-extensions >/dev/null 2>&1; then
    gnome-extensions enable muta@muta.local 2>/dev/null || true
  fi

  echo "=== [2/4] Writing systemd user session drop-ins into $systemd_user ==="
  cat > "$systemd_user/gnome-session@muta.target.d/muta.session.conf" <<'EOF'
[Unit]
Requires=gnome-session-services.target
Requires=org.gnome.Shell@muta.service
Wants=muta-daemon.service
EOF

  cat > "$systemd_user/org.gnome.Shell@muta.service.d/muta.conf" <<EOF
[Service]
ExecStart=
ExecStart=$PREFIX/bin/muta-gnome-shell${SHELL_MODE_ARGS:+ $SHELL_MODE_ARGS}
EOF

  cat > "$systemd_user/muta-daemon.service" <<EOF
[Unit]
Description=Muta AI Desktop Policy & Control Daemon
PartOf=gnome-session@muta.target
After=gnome-session-initialized.target

[Service]
Type=simple
Environment="PATH=%h/.local/bin:$ROOT_DIR/.venv/bin:$PREFIX/bin:/usr/local/bin:/usr/bin:/bin"
Environment="ACCESSIBILITY_ENABLED=1"
Environment="GNOME_ACCESSIBILITY=1"
ExecStart=$ROOT_DIR/.venv/bin/muta-daemon --policy %h/.config/muta/policy.toml
Restart=on-failure
RestartSec=2
EOF

  echo "=== [3/4] Writing FileChooser portal config & D-Bus activation service ==="
  cat > "$dbus_services/org.freedesktop.impl.portal.desktop.muta.service" <<EOF
[D-BUS Service]
Name=org.freedesktop.impl.portal.desktop.muta
Exec=$ROOT_DIR/.venv/bin/python -m muta_daemon.file_chooser_portal --policy $HOME/.config/muta/policy.toml
EOF

  cat > "$HOME/.config/xdg-desktop-portal/Muta-portals.conf" <<'EOF'
[preferred]
default=gnome;gtk
org.freedesktop.impl.portal.FileChooser=muta;gnome;gtk
EOF

  echo "=== [4/4] Reloading systemd --user ==="
  systemctl --user daemon-reload 2>/dev/null || true

  echo ""
  echo "User-level Muta session configuration installed."
  echo "Next, install the system-level GDM session files with:"
  echo "  sudo \"$ROOT_DIR/scripts/install-session.sh\" --system"
}

install_system() {
  if [[ "$EUID" -ne 0 ]]; then
    echo "Error: --system requires root privileges (run with sudo)." >&2
    exit 1
  fi

  mkdir -p "$PREFIX/bin" /usr/share/gnome-session/sessions /usr/share/wayland-sessions /usr/share/xdg-desktop-portal/portals

  if [[ -f "$ROOT_DIR/mutter/builddir/libmuta-gir-redirect.so" ]]; then
    install -m 755 "$ROOT_DIR/mutter/builddir/libmuta-gir-redirect.so" "$LIBDIR/libmuta-gir-redirect.so"
  fi

  echo "=== [1/5] Installing $PREFIX/bin/muta-gnome-shell ==="
  cat > "$PREFIX/bin/muta-gnome-shell" <<EOF
#!/usr/bin/env bash
export MUTA_PREFIX="$PREFIX"
export LD_LIBRARY_PATH="$LIBDIR:$MUTTER_LIBDIR\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
export GI_TYPELIB_PATH="$MUTTER_LIBDIR:$LIBDIR/girepository-1.0\${GI_TYPELIB_PATH:+:\$GI_TYPELIB_PATH}"
export XDG_DATA_DIRS="$PREFIX/share:\${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export ACCESSIBILITY_ENABLED=1
export GNOME_ACCESSIBILITY=1
if [[ -f "$LIBDIR/libmuta-gir-redirect.so" ]]; then
  export LD_PRELOAD="$LIBDIR/libmuta-gir-redirect.so\${LD_PRELOAD:+:\$LD_PRELOAD}"
fi
exec /usr/bin/gnome-shell "\$@"
EOF
  chmod 755 "$PREFIX/bin/muta-gnome-shell"

  echo "=== [2/5] Installing /usr/share/gnome-session/sessions/muta.session ==="
  cat > /usr/share/gnome-session/sessions/muta.session <<'EOF'
[GNOME Session]
Name=Muta
EOF

  echo "=== [3/5] Installing /usr/share/wayland-sessions/muta.desktop ==="
  cat > /usr/share/wayland-sessions/muta.desktop <<EOF
[Desktop Entry]
Name=Muta AI Desktop (Wayland)
Comment=Human + AI collaborative GNOME/Mutter desktop
Exec=/usr/bin/gnome-session --session=muta
TryExec=/usr/bin/gnome-session
Type=Application
DesktopNames=$DESKTOP_NAMES_SEMICOLON
X-GDM-SessionRegisters=true
X-GDM-CanRunHeadless=true
EOF

  echo "=== [4/5] Installing /usr/share/xdg-desktop-portal/portals/muta.portal ==="
  cat > /usr/share/xdg-desktop-portal/portals/muta.portal <<'EOF'
[portal]
DBusName=org.freedesktop.impl.portal.desktop.muta
Interfaces=org.freedesktop.impl.portal.FileChooser;
UseIn=Muta;
EOF

  echo "=== [5/5] Hardening ownership and permissions of $PREFIX (SEC-12) ==="
  chown -R root:root "$PREFIX"
  chmod -R go-w "$PREFIX"

  echo ""
  echo "System-level Muta GDM session installed."
  echo "Note: $PREFIX is now owned by root:root (non-writable by unprivileged users)."
  echo "Log out and select 'Muta AI Desktop (Wayland)' from the gear icon on the GDM login screen."
}

uninstall_user() {
  local systemd_user="$HOME/.config/systemd/user"
  rm -rf \
    "$systemd_user/gnome-session@muta.target.d" \
    "$systemd_user/org.gnome.Shell@muta.service.d" \
    "$systemd_user/muta-daemon.service" \
    "$HOME/.local/share/dbus-1/services/org.freedesktop.impl.portal.desktop.muta.service" \
    "$HOME/.config/xdg-desktop-portal/Muta-portals.conf"
  systemctl --user daemon-reload 2>/dev/null || true
  echo "Removed user-level Muta session files."
}

uninstall_system() {
  if [[ "$EUID" -ne 0 ]]; then
    echo "Error: --uninstall-system requires root privileges (run with sudo)." >&2
    exit 1
  fi
  rm -f \
    "$PREFIX/bin/muta-gnome-shell" \
    /usr/share/gnome-session/sessions/muta.session \
    /usr/share/wayland-sessions/muta.desktop \
    /usr/share/xdg-desktop-portal/portals/muta.portal
  echo "Removed system-level Muta GDM session files."
}

case "$ACTION" in
  user) install_user ;;
  --system|system) install_system ;;
  --uninstall|uninstall) uninstall_user ;;
  --uninstall-system|uninstall-system) uninstall_system ;;
  *)
    echo "Usage: $0 [user|--system|--uninstall|--uninstall-system]" >&2
    exit 1
    ;;
esac
