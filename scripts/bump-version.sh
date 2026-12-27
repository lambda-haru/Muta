#!/usr/bin/env bash
set -euo pipefail

# Synchronizes Muta's SemVer across VERSION, Python packages, GNOME Shell extension,
# and promotes `## [Unreleased]` in CHANGELOG.md to `## [<new-version>] - YYYY-MM-DD`.
#
# Usage:
#   ./scripts/bump-version.sh <new-version> [--tag]
# Example:
#   ./scripts/bump-version.sh 0.1.1

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <semver> [--tag]" >&2
  exit 1
fi

NEW_VER="${1#v}"
DO_TAG="${2:-}"

if ! [[ "$NEW_VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then
  echo "Error: '$NEW_VER' is not a valid SemVer string (e.g. 0.1.1 or 0.2.0-rc.1)." >&2
  exit 1
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OLD_VER="$(tr -d '[:space:]' < "$ROOT_DIR/VERSION" 2>/dev/null || echo "0.0.0")"

echo "$NEW_VER" > "$ROOT_DIR/VERSION"

python3 - "$ROOT_DIR" "$NEW_VER" "$OLD_VER" <<'PY'
import datetime
import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
new_ver = sys.argv[2]
old_ver = sys.argv[3]

def replace_once(path: Path, pattern: str, repl: str) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, repl, text, count=1, flags=re.MULTILINE)
    if count != 1:
        raise RuntimeError(f"Expected 1 match in {path}, got {count}")
    path.write_text(updated, encoding="utf-8")

replace_once(root / "daemon/pyproject.toml", r'^version\s*=\s*"[^"]+"', f'version = "{new_ver}"')
replace_once(root / "daemon/src/muta_daemon/__init__.py", r'^__version__\s*=\s*"[^"]+"', f'__version__ = "{new_ver}"')
replace_once(root / "mcp-server/pyproject.toml", r'^version\s*=\s*"[^"]+"', f'version = "{new_ver}"')
replace_once(root / "mcp-server/src/muta_mcp/__init__.py", r'^__version__\s*=\s*"[^"]+"', f'__version__ = "{new_ver}"')

pkg_path = root / "shell-extension/package.json"
pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
pkg["version"] = new_ver
pkg_path.write_text(json.dumps(pkg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

meta_path = root / "shell-extension/metadata.json"
meta = json.loads(meta_path.read_text(encoding="utf-8"))
if new_ver != old_ver:
    meta["version"] = int(meta.get("version", 0)) + 1
meta["version-name"] = new_ver
meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

changelog_path = root / "CHANGELOG.md"
if changelog_path.is_file() and new_ver != old_ver:
    cl = changelog_path.read_text(encoding="utf-8")
    today = datetime.date.today().isoformat()
    if f"## [{new_ver}]" not in cl and "## [Unreleased]" in cl:
        cl = cl.replace(
            "## [Unreleased]",
            f"## [Unreleased]\n\n## [{new_ver}] - {today}",
            1,
        )
        changelog_path.write_text(cl, encoding="utf-8")
        print(f"Promoted CHANGELOG.md [Unreleased] -> [{new_ver}] - {today}")

for readme_name in ("README.md", "README.ja.md"):
    rp = root / readme_name
    if rp.is_file() and new_ver != old_ver:
        txt = rp.read_text(encoding="utf-8")
        txt = re.sub(r'badge/version-[0-9A-Za-z._-]+-blue\.svg', f'badge/version-{new_ver}-blue.svg', txt)
        txt = txt.replace(f"Status (`v{old_ver}`)", f"Status (`v{new_ver}`)")
        txt = txt.replace(f"ステータス（`v{old_ver}`）", f"ステータス（`v{new_ver}`）")
        txt = txt.replace(f"(currently {old_ver})", f"(currently {new_ver})")
        txt = txt.replace(f"（現在 {old_ver}）", f"（現在 {new_ver}）")
        rp.write_text(txt, encoding="utf-8")

print(f"Updated all manifests: {old_ver} -> {new_ver} (extension integer version={meta['version']})")
PY

if [[ -d "$ROOT_DIR/shell-extension/node_modules" ]] && command -v npm >/dev/null 2>&1; then
  echo "Rebuilding shell-extension/dist/ to keep metadata.json and compiled JS in sync..."
  npm --prefix "$ROOT_DIR/shell-extension" run build
fi

if [[ "$DO_TAG" == "--tag" ]]; then
  echo "Creating annotated git tag v$NEW_VER..."
  git -C "$ROOT_DIR" tag -a "v$NEW_VER" -m "Release v$NEW_VER"
  echo "Created tag v$NEW_VER. Push with: git push origin main v$NEW_VER"
else
  echo ""
  echo "Next steps:"
  echo "  git diff"
  echo "  git add VERSION CHANGELOG.md daemon/ mcp-server/ shell-extension/"
  echo "  git commit -m \"Release v$NEW_VER\""
  echo "  git tag -a v$NEW_VER -m \"Release v$NEW_VER\""
  echo "  git push origin main v$NEW_VER"
fi
