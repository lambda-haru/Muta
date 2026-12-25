#!/usr/bin/env bash
set -euo pipefail

echo "=== Muta 開発環境セットアップ (Ubuntu 26.04 / GNOME 50.1) ==="

# 1. deb-src が無効な場合は一時案内または有効化
if ! grep -Eq 'Types:.*deb-src' /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null; then
  echo "[1/4] /etc/apt/sources.list.d/ubuntu.sources に deb-src を有効化します..."
  sudo sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/ubuntu.sources
fi

echo "[2/4] apt update および Mutter ビルド依存・基本ツールのインストール..."
sudo apt-get update
sudo apt-get build-dep -y mutter
sudo apt-get install -y \
  meson \
  ninja-build \
  python3-venv \
  bubblewrap \
  gobject-introspection \
  libgirepository-2.0-dev \
  dbus-x11 \
  libxkbcommon-dev \
  wayland-protocols \
  git

echo "[3/4] /opt/muta の作成（現在のユーザ所有にして sudo なしで install 可能にする）..."
sudo mkdir -p /opt/muta
sudo chown -R "$USER:$USER" /opt/muta

echo "[4/4] uv のインストール確認..."
if ! command -v uv >/dev/null 2>&1; then
  if command -v pipx >/dev/null 2>&1; then
    pipx install uv
  else
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
fi

echo "=== セットアップ完了 ==="
meson --version
uv --version || "$HOME/.local/bin/uv" --version
