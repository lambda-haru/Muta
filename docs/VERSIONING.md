# Versioning & Release Policy

Muta follows [Semantic Versioning 2.0.0](https://semver.org/) and [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/).

## 1. Core Principles

1. **Never rewrite or move a published Git tag.**
   Once `vX.Y.Z` is pushed to GitHub, it is immutable. Post-release fixes go into the next version (`vX.Y.(Z+1)`), never by force-moving an existing tag.
2. **Accumulate changes under `## [Unreleased]` on `main`.**
   Individual commits do not bump the version number. Each user-visible fix or feature is recorded under `## [Unreleased]` in [CHANGELOG.md](../CHANGELOG.md).
3. **Cut a release intentionally when ready.**
   Multiple related fixes/features can be batched into a single release, or an urgent fix (e.g., broken IME on X11) can be released immediately as a patch release.

---

## 2. Version Bump Rules (`MAJOR.MINOR.PATCH`)

While Muta is in **`0.x.y` (pre-1.0)**:

| Bump | Example | When to use |
|---|---|---|
| **PATCH** (`z`) | `0.1.0` → `0.1.1` | Bug fixes (e.g., X11/XWayland IME fix, sidebar focus/scroll fix), installer/script fixes, documentation improvements. No new features or breaking changes. |
| **MINOR** (`y`) | `0.1.1` → `0.2.0` | New user-facing features, new MCP tools or D-Bus methods, new policy/UI settings, or breaking changes during `0.x`. |
| **MAJOR** (`x`) | `0.x.y` → `1.0.0` | First stable release once Layer 1–4 APIs (D-Bus, MCP, `policy.toml`) and real GDM session behavior are stabilized. |

Pre-releases (optional for large refactors): `0.2.0-rc.1` (tagged `v0.2.0-rc.1`).

---

## 3. Versioned Files (Single Source of Truth)

All version fields are synchronized by [`scripts/bump-version.sh`](../scripts/bump-version.sh):

- `VERSION` (root SemVer string)
- `daemon/pyproject.toml` & `daemon/src/muta_daemon/__init__.py` (`muta-daemon --version`)
- `mcp-server/pyproject.toml` & `mcp-server/src/muta_mcp/__init__.py` (`muta-mcp --version`)
- `shell-extension/package.json` & `shell-extension/metadata.json` (`version-name` + monotonically increasing integer `version`)
- `CHANGELOG.md` (`## [Unreleased]` → `## [X.Y.Z] - YYYY-MM-DD`)

---

## 4. Standard Release Checklist

1. Ensure tests, extension build, and Mutter patch export are clean:
   ```bash
   ./scripts/apply-mutter-patches.sh export   # if mutter/ was modified
   npm --prefix shell-extension run typecheck
   npm --prefix shell-extension run build
   dbus-run-session -- .venv/bin/pytest -v daemon/tests mcp-server/tests
   ```
2. Verify all changes since the last tag are summarized under `## [Unreleased]` in `CHANGELOG.md`.
3. Bump version across all manifests and promote `[Unreleased]` in `CHANGELOG.md`:
   ```bash
   ./scripts/bump-version.sh 0.1.1
   ```
4. Review `git diff`, commit the release, create the annotated tag, and push:
   ```bash
   git add VERSION CHANGELOG.md daemon/ mcp-server/ shell-extension/
   git commit -m "Release v0.1.1"
   git tag -a v0.1.1 -m "Release v0.1.1"
   git push origin main v0.1.1
   ```
