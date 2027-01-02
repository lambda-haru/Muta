#!/usr/bin/env bash
set -euo pipefail

# Installs Muta build/runtime dependencies, sets up the Python workspace (.venv via uv),
# and installs GNOME Shell extension TypeScript dependencies.
# Primary target: Ubuntu / Debian with GNOME 50 / Mutter 50.x.
# For Fedora / Arch Linux equivalents, see README.md.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX="${MUTA_PREFIX:-/opt/muta}"

echo "=== Muta Development & Runtime Setup (prefix=$PREFIX) ==="

if command -v apt-get >/dev/null 2>&1; then
  # 1. Enable deb-src if present on Ubuntu/Debian so `apt-get build-dep mutter` works
  if [[ -f /etc/apt/sources.list.d/ubuntu.sources ]] && ! grep -Eq 'Types:.*deb-src' /etc/apt/sources.list.d/ubuntu.sources; then
    echo "[1/5] Enabling deb-src in /etc/apt/sources.list.d/ubuntu.sources..."
    sudo sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources
  fi

  echo "[2/5] Installing Mutter build deps, GTK4/Adwaita/AT-SPI2 bindings, bwrap, and Node.js..."
  sudo apt-get update
  sudo apt-get build-dep -y mutter
  sudo apt-get install -y \
    meson \
    ninja-build \
    gcc \
    git \
    curl \
    nodejs \
    npm \
    python3-venv \
    python3-gi \
    python3-gi-cairo \
    gir1.2-gtk-4.0 \
    gir1.2-adw-1 \
    gir1.2-atspi-2.0 \
    at-spi2-core \
    bubblewrap \
    xdg-dbus-proxy \
    gobject-introspection \
    libgirepository-2.0-dev \
    dbus-x11 \
    libxkbcommon-dev \
    wayland-protocols
else
  echo "Notice: apt-get not found. Please install Mutter 50 build dependencies, bubblewrap, Node.js/npm, Python 3.11+, PyGObject (GTK4, libadwaita, AT-SPI2), and meson/ninja via your distro package manager (see README.md)."
fi

echo "[3/5] Preparing $PREFIX (root:root hardened system prefix; SEC-12/SEC-25)..."
if [[ "$PREFIX" == /opt/* || "$PREFIX" == /usr/* ]]; then
  sudo mkdir -p "$PREFIX"
  sudo chown -R root:root "$PREFIX"
  sudo chmod -R go-w "$PREFIX"
else
  mkdir -p "$PREFIX"
fi

echo "[4/5] Ensuring uv is installed..."
if ! command -v uv >/dev/null 2>&1; then
  if command -v pipx >/dev/null 2>&1; then
    pipx install uv
  else
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
fi
export PATH="$HOME/.local/bin:$PATH"

echo "[5/5] Installing Python workspace (.venv with system PyGObject access) and Shell extension deps..."
cd "$ROOT_DIR"
if [[ ! -d "$ROOT_DIR/.venv" ]]; then
  uv venv --system-site-packages "$ROOT_DIR/.venv"
fi
uv sync --inexact
if command -v npm >/dev/null 2>&1; then
  npm --prefix "$ROOT_DIR/shell-extension" install
fi

echo "=== Setup complete ==="
meson --version
uv --version
node --version 2>/dev/null || true
