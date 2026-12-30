"""AT-SPI2 accessibility tree reader, snapshot cache, diffing, and action invocation.

Design guarantees:
- Unconditionally strips/redacts ROLE_PASSWORD_TEXT nodes (never reads password values).
- Assigns compact ref IDs (`e1`, `e2`, ...) per snapshot with window-relative coordinates.
- Supports `diff_from` snapshot comparison and `max_depth` / `max_nodes` truncation.
- Reports `fallback_to_vision: true` when a window yields an empty/opaque AT-SPI2 tree.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .errors import ERR_NOT_FOUND, ERR_PERMISSION_DENIED, ERR_STALE_SNAPSHOT, MutaError

try:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    ATSPI_AVAILABLE = True
except Exception:  # pragma: no cover
    Atspi = None
    ATSPI_AVAILABLE = False


PASSWORD_ROLE_NAMES = {"password text", "password-text", "password_text"}

# Nameless GTK/Qt layout wrappers whose bounds/states/actions/text are never needed
# individually; skipping their AT-SPI2 D-Bus IPCs and splicing their children cuts
# snapshot latency by 3-5x and keeps the node budget focused on interactive elements.
STRUCTURAL_CONTAINER_ROLES = {
    "filler",
    "panel",
    "scroll pane",
    "viewport",
    "grouping",
    "split pane",
    "box",
    "scroll bar",
    "separator",
}

INTERACTIVE_ROLES = {
    "push button",
    "toggle button",
    "check box",
    "radio button",
    "menu item",
    "check menu item",
    "radio menu item",
    "text",
    "entry",
    "combo box",
    "spin button",
    "link",
    "page tab",
    "list item",
    "table cell",
    "tree item",
    "slider",
}


@dataclass
class A11yNode:
    ref: str
    role: str
    name: str
    bounds: list[int]  # [x, y, w, h] relative to window top-left
    states: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    text_preview: str = ""
    children: list[A11yNode] = field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "ref": self.ref,
            "role": self.role,
        }
        if self.name:
            d["name"] = self.name
        if any(self.bounds):
            d["bounds"] = self.bounds
        if self.states:
            d["states"] = self.states
        if self.actions:
            d["actions"] = self.actions
        if self.text_preview:
            d["text"] = self.text_preview
        if self.children:
            d["children"] = [c.to_compact_dict() for c in self.children]
        return d

    def signature(self) -> tuple[Any, ...]:
        return (self.role, self.name, tuple(self.bounds), tuple(self.states), self.text_preview)


@dataclass
class SnapshotRecord:
    snapshot_id: str
    window_id: int
    created_at: float
    root: A11yNode | None
    nodes_by_ref: dict[str, A11yNode]
    accessible_by_ref: dict[str, Any]
    truncated: bool
    fallback_to_vision: bool


class A11yService:
    """AT-SPI2 snapshot and action manager."""

    def __init__(self, max_cached_snapshots: int = 32) -> None:
        self._lock = threading.RLock()
        self._snapshots: dict[str, SnapshotRecord] = {}
        self._latest_by_window: dict[int, str] = {}
        self._max_cached = max_cached_snapshots

    def list_atspi_windows(self) -> list[dict[str, Any]]:
        """Enumerate top-level accessible frames currently visible on the AT-SPI2 bus."""
        if not ATSPI_AVAILABLE:
            return []
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            return []

        windows: list[dict[str, Any]] = []
        app_count = desktop.get_child_count()
        for i in range(app_count):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            try:
                app_name = app.get_name() or ""
                pid = app.get_process_id()
                win_count = app.get_child_count()
            except Exception:
                continue
            for j in range(win_count):
                win = app.get_child_at_index(j)
                if win is None:
                    continue
                try:
                    title = win.get_name() or ""
                    role = win.get_role_name() or ""
                    bounds = _get_extents_screen(win)
                    windows.append({
                        "app_name": app_name,
                        "pid": pid,
                        "title": title,
                        "role": role,
                        "geometry": bounds,
                        "app_index": i,
                        "win_index": j,
                    })
                except Exception:
                    continue
        return windows

    def get_snapshot(
        self,
        window_id: int,
        *,
        pid: int | None = None,
        title: str | None = None,
        app_id: str | None = None,
        geometry: list[int] | None = None,
        excluded_windows: list[dict[str, Any]] | None = None,
        diff_from: str | None = None,
        max_depth: int = 12,
        max_nodes: int = 250,
    ) -> tuple[str, str, bool]:
        """Capture an AT-SPI2 tree snapshot for the target window.

        Returns (snapshot_id, tree_json, truncated).
        """
        win_acc = self._find_window_accessible(
            pid=pid,
            title=title,
            app_id=app_id,
            geometry=geometry,
            excluded_windows=excluded_windows,
        )
        if win_acc is None:
            # No AT-SPI2 window found -> return vision fallback snapshot cleanly
            return self._store_empty_snapshot(window_id, reason="No matching AT-SPI2 accessible frame")

        return self.snapshot_from_accessible(
            window_id,
            win_acc,
            diff_from=diff_from,
            max_depth=max_depth,
            max_nodes=max_nodes,
        )

    def snapshot_from_accessible(
        self,
        window_id: int,
        win_acc: Any,
        *,
        diff_from: str | None = None,
        max_depth: int = 12,
        max_nodes: int = 250,
    ) -> tuple[str, str, bool]:
        """Walk an AT-SPI2 accessible root, pruning nameless structural wrappers."""
        win_x, win_y, _, _ = _get_extents_screen(win_acc)
        nodes_by_ref: dict[str, A11yNode] = {}
        accessible_by_ref: dict[str, Any] = {}
        counter = [0]
        visited = [0]
        max_visited = max(max_nodes * 8, 1200)
        truncated = [False]

        def _walk(acc: Any, depth: int) -> list[A11yNode]:
            if acc is None:
                return []
            if depth > max_depth or counter[0] >= max_nodes or visited[0] >= max_visited:
                truncated[0] = True
                return []
            visited[0] += 1

            try:
                role_enum = acc.get_role()
                role_name = (acc.get_role_name() or "").lower()
            except Exception:
                return []

            # Hard security invariant: never expose password fields or their contents
            if (ATSPI_AVAILABLE and role_enum == Atspi.Role.PASSWORD_TEXT) or role_name in PASSWORD_ROLE_NAMES:
                return []

            try:
                name = (acc.get_name() or "").strip()
            except Exception:
                name = ""

            # Skip expensive per-node AT-SPI2 IPCs on nameless layout containers;
            # splice their children directly into the parent node.
            if depth > 0 and not name and role_name in STRUCTURAL_CONTAINER_ROLES:
                spliced: list[A11yNode] = []
                try:
                    n_children = acc.get_child_count()
                except Exception:
                    n_children = 0
                for idx in range(n_children):
                    if counter[0] >= max_nodes or visited[0] >= max_visited:
                        truncated[0] = True
                        break
                    try:
                        child_acc = acc.get_child_at_index(idx)
                    except Exception:
                        continue
                    spliced.extend(_walk(child_acc, depth + 1))
                return spliced

            counter[0] += 1
            ref = f"e{counter[0]}"

            sx, sy, sw, sh = _get_extents_screen(acc)
            rel_bounds = [sx - win_x, sy - win_y, sw, sh] if (sw > 0 or sh > 0) else [0, 0, 0, 0]
            states = _extract_key_states(acc)
            actions = _extract_actions(acc)
            text_preview = _extract_safe_text(acc, role_name)

            children: list[A11yNode] = []
            try:
                n_children = acc.get_child_count()
            except Exception:
                n_children = 0

            for idx in range(n_children):
                if counter[0] >= max_nodes or visited[0] >= max_visited:
                    truncated[0] = True
                    break
                try:
                    child_acc = acc.get_child_at_index(idx)
                except Exception:
                    continue
                children.extend(_walk(child_acc, depth + 1))

            node = A11yNode(
                ref=ref,
                role=role_name,
                name=name,
                bounds=rel_bounds,
                states=states,
                actions=actions,
                text_preview=text_preview,
                children=children,
            )
            nodes_by_ref[ref] = node
            accessible_by_ref[ref] = acc
            return [node]

        roots = _walk(win_acc, 0)
        root = roots[0] if roots else None
        # Heuristic: if tree has <= 2 nodes and no interactive children, recommend vision fallback
        interactive_count = sum(
            1 for n in nodes_by_ref.values() if n.role in INTERACTIVE_ROLES or bool(n.actions)
        )
        fallback_to_vision = root is None or (len(nodes_by_ref) <= 2 and interactive_count == 0)

        snap_id = f"snap_{uuid.uuid4().hex[:10]}"
        rec = SnapshotRecord(
            snapshot_id=snap_id,
            window_id=window_id,
            created_at=time.time(),
            root=root,
            nodes_by_ref=nodes_by_ref,
            accessible_by_ref=accessible_by_ref,
            truncated=truncated[0],
            fallback_to_vision=fallback_to_vision,
        )

        payload: dict[str, Any] = {
            "snapshot_id": snap_id,
            "window_id": window_id,
            "node_count": len(nodes_by_ref),
            "truncated": truncated[0],
            "fallback_to_vision": fallback_to_vision,
        }

        with self._lock:
            prev = self._snapshots.get(diff_from) if diff_from else None
            if prev is not None:
                payload["diff_from"] = diff_from
                payload["diff"] = _compute_snapshot_diff(prev, rec)
            else:
                payload["tree"] = root.to_compact_dict() if root else None

            self._store_snapshot_locked(rec)

        return snap_id, json.dumps(payload, ensure_ascii=False), truncated[0]

    def build_snapshot_from_nodes(
        self, window_id: int, root: A11yNode | None, *, diff_from: str | None = None
    ) -> tuple[str, str, bool]:
        """Helper for unit tests and synthetic trees (without requiring live AT-SPI2 bus)."""
        nodes_by_ref: dict[str, A11yNode] = {}

        def _collect(n: A11yNode) -> A11yNode | None:
            if n.role.lower() in PASSWORD_ROLE_NAMES:
                return None
            filtered_children = [c for ch in n.children if (c := _collect(ch)) is not None]
            clean = A11yNode(
                ref=n.ref,
                role=n.role,
                name=n.name,
                bounds=list(n.bounds),
                states=list(n.states),
                actions=list(n.actions),
                text_preview=n.text_preview,
                children=filtered_children,
            )
            nodes_by_ref[clean.ref] = clean
            return clean

        clean_root = _collect(root) if root is not None else None
        interactive_count = sum(
            1 for n in nodes_by_ref.values() if n.role.lower() in INTERACTIVE_ROLES or bool(n.actions)
        )
        fallback = clean_root is None or (len(nodes_by_ref) <= 2 and interactive_count == 0)

        snap_id = f"snap_{uuid.uuid4().hex[:10]}"
        rec = SnapshotRecord(
            snapshot_id=snap_id,
            window_id=window_id,
            created_at=time.time(),
            root=clean_root,
            nodes_by_ref=nodes_by_ref,
            accessible_by_ref={},
            truncated=False,
            fallback_to_vision=fallback,
        )
        payload: dict[str, Any] = {
            "snapshot_id": snap_id,
            "window_id": window_id,
            "node_count": len(nodes_by_ref),
            "truncated": False,
            "fallback_to_vision": fallback,
        }
        with self._lock:
            prev = self._snapshots.get(diff_from) if diff_from else None
            if prev is not None:
                payload["diff_from"] = diff_from
                payload["diff"] = _compute_snapshot_diff(prev, rec)
            else:
                payload["tree"] = clean_root.to_compact_dict() if clean_root else None
            self._store_snapshot_locked(rec)
        return snap_id, json.dumps(payload, ensure_ascii=False), False

    def get_latest_snapshot(self, window_id: int) -> SnapshotRecord | None:
        with self._lock:
            sid = self._latest_by_window.get(window_id)
            return self._snapshots.get(sid) if sid else None

    def get_ref_bounds(self, window_id: int, snapshot_id: str, ref_id: str) -> list[int]:
        rec = self._validate_snapshot(window_id, snapshot_id)
        node = rec.nodes_by_ref.get(ref_id)
        if node is None:
            raise MutaError(ERR_NOT_FOUND, f"Ref '{ref_id}' not found in snapshot '{snapshot_id}'")
        return list(node.bounds)

    def read_window_text(
        self,
        window_id: int,
        *,
        pid: int | None = None,
        title: str | None = None,
        app_id: str | None = None,
        geometry: list[int] | None = None,
        excluded_windows: list[dict[str, Any]] | None = None,
        snapshot_id: str | None = None,
        ref_id: str | None = None,
        max_chars: int = 32000,
        max_depth: int = 24,
        max_nodes: int = 3000,
    ) -> dict[str, Any]:
        """Non-destructively read full accessible text from a window or specific ref node.

        Unlike `get_snapshot()` (which truncates previews to 120 chars per node), this reads
        full `Atspi.Text` contents up to `max_chars` while strictly redacting password fields.
        """
        clamped_chars = max(1, min(int(max_chars or 32000), 200_000))

        if snapshot_id and ref_id:
            rec = self._validate_snapshot(window_id, snapshot_id)
            node = rec.nodes_by_ref.get(ref_id)
            if node is None:
                raise MutaError(ERR_NOT_FOUND, f"Ref '{ref_id}' not found in snapshot '{snapshot_id}'")
            if node.role.lower() in PASSWORD_ROLE_NAMES:
                raise MutaError(ERR_PERMISSION_DENIED, "Password field reading blocked")
            acc = rec.accessible_by_ref.get(ref_id)
            if acc is not None:
                res = self.read_text_from_accessible(
                    acc, max_chars=clamped_chars, max_depth=max_depth, max_nodes=max_nodes
                )
                res["window_id"] = window_id
                res["ref"] = ref_id
                return res
            # Synthetic / cached node fallback (no live AT-SPI2 object)
            parts: list[str] = []
            self._collect_synthetic_node_text(node, parts, clamped_chars)
            joined = "\n".join(parts)
            truncated = len(joined) > clamped_chars
            if truncated:
                joined = joined[:clamped_chars]
            return {
                "window_id": window_id,
                "ref": ref_id,
                "text": joined,
                "char_count": len(joined),
                "node_count": len(parts),
                "truncated": truncated,
                "fallback_to_copy_or_vision": len(joined.strip()) == 0,
            }

        win_acc = self._find_window_accessible(
            pid=pid,
            title=title,
            app_id=app_id,
            geometry=geometry,
            excluded_windows=excluded_windows,
        )
        if win_acc is None:
            return {
                "window_id": window_id,
                "text": "",
                "char_count": 0,
                "node_count": 0,
                "truncated": False,
                "fallback_to_copy_or_vision": True,
                "reason": "No matching AT-SPI2 accessible frame",
            }

        res = self.read_text_from_accessible(
            win_acc, max_chars=clamped_chars, max_depth=max_depth, max_nodes=max_nodes
        )
        res["window_id"] = window_id
        return res

    def _collect_synthetic_node_text(self, node: A11yNode, out: list[str], budget: int) -> None:
        if node.role.lower() in PASSWORD_ROLE_NAMES:
            return
        if sum(len(x) for x in out) >= budget:
            return
        txt = (node.text_preview or "").strip("\r")
        if txt.strip():
            out.append(txt)
        elif not node.children and node.name:
            out.append(node.name)
        for ch in node.children:
            self._collect_synthetic_node_text(ch, out, budget)

    def read_text_from_accessible(
        self,
        root_acc: Any,
        *,
        max_chars: int = 32000,
        max_depth: int = 24,
        max_nodes: int = 3000,
    ) -> dict[str, Any]:
        """Extract readable text from an AT-SPI2 subtree without 120-char preview truncation."""
        clamped_chars = max(1, min(int(max_chars or 32000), 200_000))
        chunks: list[str] = []
        total_chars = [0]
        visited = [0]
        truncated = [False]
        seen_last = [""]

        text_leaf_roles = {
            "label",
            "heading",
            "paragraph",
            "static",
            "text",
            "entry",
            "terminal",
            "document web",
            "document text",
            "document frame",
            "list item",
            "table cell",
            "tree item",
            "link",
            "section",
            "article",
        }

        def _append_chunk(raw: str) -> None:
            # Strip U+FFFC embedded-object placeholders inserted by browser/Electron AT-SPI2
            cleaned = raw.replace("\ufffc", "").strip("\r")
            if not cleaned.strip():
                return
            if cleaned == seen_last[0]:
                return
            remaining = clamped_chars - total_chars[0]
            if remaining <= 0:
                truncated[0] = True
                return
            if len(cleaned) > remaining:
                chunks.append(cleaned[:remaining])
                total_chars[0] += remaining
                truncated[0] = True
                seen_last[0] = cleaned[:remaining]
                return
            chunks.append(cleaned)
            total_chars[0] += len(cleaned) + 1
            seen_last[0] = cleaned

        def _walk(acc: Any, depth: int) -> None:
            if acc is None:
                return
            if depth > max_depth or visited[0] >= max_nodes or total_chars[0] >= clamped_chars:
                truncated[0] = True
                return
            visited[0] += 1

            try:
                role_enum = acc.get_role()
                role_name = (acc.get_role_name() or "").lower()
            except Exception:
                return

            # Hard security invariant: never read password fields or their descendants
            if (ATSPI_AVAILABLE and role_enum == Atspi.Role.PASSWORD_TEXT) or role_name in PASSWORD_ROLE_NAMES:
                return

            try:
                n_children = acc.get_child_count()
            except Exception:
                n_children = 0

            extracted_here = False
            try:
                t_iface = acc.get_text_iface()
                if t_iface is not None:
                    char_count = int(t_iface.get_character_count() or 0)
                    if char_count > 0:
                        remaining = clamped_chars - total_chars[0]
                        if remaining <= 0:
                            truncated[0] = True
                            return
                        read_n = min(char_count, remaining + 64)
                        raw_txt = t_iface.get_text(0, read_n) or ""
                        # Skip pure embedded-object containers that just hold U+FFFC for children
                        non_placeholder = raw_txt.replace("\ufffc", "").strip()
                        if non_placeholder:
                            _append_chunk(raw_txt)
                            extracted_here = True
                            if char_count > read_n:
                                truncated[0] = True
                            # Leaf text widget (e.g. terminal/editor/entry) already exposed full text
                            if n_children == 0 or role_name in ("terminal", "entry", "text"):
                                return
            except Exception:
                pass

            if not extracted_here and n_children == 0 and role_name in text_leaf_roles:
                try:
                    nm = (acc.get_name() or "").strip()
                    if nm:
                        _append_chunk(nm)
                except Exception:
                    pass

            for idx in range(n_children):
                if visited[0] >= max_nodes or total_chars[0] >= clamped_chars:
                    truncated[0] = True
                    break
                try:
                    child_acc = acc.get_child_at_index(idx)
                except Exception:
                    continue
                _walk(child_acc, depth + 1)

        _walk(root_acc, 0)
        full_text = "\n".join(chunks)
        if len(full_text) > clamped_chars:
            full_text = full_text[:clamped_chars]
            truncated[0] = True

        return {
            "text": full_text,
            "char_count": len(full_text),
            "node_count": visited[0],
            "truncated": truncated[0],
            "fallback_to_copy_or_vision": len(full_text.strip()) == 0,
        }

    def invoke_action(
        self,
        window_id: int,
        snapshot_id: str,
        ref_id: str,
        action: str = "click",
        value: str = "",
    ) -> bool:
        """Attempt direct AT-SPI2 action invocation; returns False if fallback to seat1 click needed."""
        rec = self._validate_snapshot(window_id, snapshot_id)
        node = rec.nodes_by_ref.get(ref_id)
        if node is None:
            raise MutaError(ERR_NOT_FOUND, f"Ref '{ref_id}' not found in snapshot '{snapshot_id}'")
        if node.role.lower() in PASSWORD_ROLE_NAMES:
            raise MutaError(ERR_PERMISSION_DENIED, "Password field interaction blocked")

        acc = rec.accessible_by_ref.get(ref_id)
        if acc is None or not ATSPI_AVAILABLE:
            return False

        try:
            if action == "set_value" and value:
                editable = acc.get_editable_text_iface()
                if editable is not None:
                    editable.set_text_contents(value)
                    return True
                return False

            action_iface = acc.get_action_iface()
            if action_iface is None:
                return False
            n = action_iface.get_n_actions()
            target_idx = -1
            for i in range(n):
                aname = (action_iface.get_action_name(i) or "").lower()
                if aname == action.lower() or (action == "click" and aname in ("click", "press", "activate")):
                    target_idx = i
                    break
            if target_idx >= 0:
                return bool(action_iface.do_action(target_idx))
        except Exception:
            return False
        return False

    def _validate_snapshot(self, window_id: int, snapshot_id: str) -> SnapshotRecord:
        with self._lock:
            latest = self._latest_by_window.get(window_id)
            if latest != snapshot_id:
                raise MutaError(
                    ERR_STALE_SNAPSHOT,
                    f"Snapshot '{snapshot_id}' is stale for window {window_id} (latest: {latest})",
                )
            rec = self._snapshots.get(snapshot_id)
            if rec is None:
                raise MutaError(ERR_STALE_SNAPSHOT, f"Snapshot '{snapshot_id}' expired")
            return rec

    def _store_empty_snapshot(self, window_id: int, reason: str) -> tuple[str, str, bool]:
        snap_id = f"snap_{uuid.uuid4().hex[:10]}"
        rec = SnapshotRecord(
            snapshot_id=snap_id,
            window_id=window_id,
            created_at=time.time(),
            root=None,
            nodes_by_ref={},
            accessible_by_ref={},
            truncated=False,
            fallback_to_vision=True,
        )
        with self._lock:
            self._store_snapshot_locked(rec)
        payload = {
            "snapshot_id": snap_id,
            "window_id": window_id,
            "node_count": 0,
            "truncated": False,
            "fallback_to_vision": True,
            "reason": reason,
            "tree": None,
        }
        return snap_id, json.dumps(payload, ensure_ascii=False), False

    def _store_snapshot_locked(self, rec: SnapshotRecord) -> None:
        self._snapshots[rec.snapshot_id] = rec
        self._latest_by_window[rec.window_id] = rec.snapshot_id
        while len(self._snapshots) > self._max_cached:
            oldest_key = min(self._snapshots, key=lambda k: self._snapshots[k].created_at)
            if oldest_key in self._latest_by_window.values():
                break
            del self._snapshots[oldest_key]

    def _find_window_accessible(
        self,
        *,
        pid: int | None,
        title: str | None,
        app_id: str | None,
        geometry: list[int] | None = None,
        excluded_windows: list[dict[str, Any]] | None = None,
    ) -> Any:
        if not ATSPI_AVAILABLE:
            return None
        desktop = Atspi.get_desktop(0)
        if desktop is None:
            return None

        target_geom = list(geometry) if (geometry and len(geometry) == 4) else None
        candidates: list[tuple[int, int, str, list[int], Any]] = []

        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            try:
                app_pid = int(app.get_process_id())
                app_name = (app.get_name() or "").lower()
            except Exception:
                continue

            # When PID is known, strictly reject unrelated PIDs unless title+geometry match
            # (prevents cross-window fallback onto an unrelated OWNER_USER instance).
            pid_match = pid is not None and pid > 0 and app_pid == pid
            if pid is not None and pid > 0 and not pid_match:
                if not title:
                    continue

            for j in range(app.get_child_count()):
                win = app.get_child_at_index(j)
                if win is None:
                    continue
                try:
                    wtitle = win.get_name() or ""
                except Exception:
                    wtitle = ""

                wbounds = _get_extents_screen(win)
                score = 0
                if pid_match:
                    score += 10
                if title and wtitle == title:
                    score += 12
                elif title and title.lower() in wtitle.lower():
                    score += 4
                if app_id and app_id.lower().split(".")[-1] in app_name:
                    score += 3

                if target_geom and (wbounds[2] > 0 and wbounds[3] > 0):
                    dw = abs(wbounds[2] - int(target_geom[2]))
                    dh = abs(wbounds[3] - int(target_geom[3]))
                    if dw <= 64 and dh <= 64:
                        score += 10
                        dx = abs(wbounds[0] - int(target_geom[0]))
                        dy = abs(wbounds[1] - int(target_geom[1]))
                        if dx <= 64 and dy <= 64 and (wbounds[0] != 0 or wbounds[1] != 0):
                            score += 4

                # Require at least PID match or exact title match (never match on app_id suffix alone)
                if score >= 10:
                    candidates.append((score, app_pid, wtitle, wbounds, win))

        if not candidates:
            return None

        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score = candidates[0][0]
        top_matches = [c for c in candidates if c[0] == best_score]

        # If multiple accessible frames tie for the exact same PID/title/size (e.g., two Chrome
        # windows with identical titles where one is OWNER_USER), fail safely to vision fallback.
        if len(top_matches) > 1:
            return None

        _score, best_pid, best_title, best_bounds, best_win = top_matches[0]

        # Guard against colliding with a known non-readable OWNER_USER window sharing the same PID
        for ex in excluded_windows or []:
            ex_pid = int(ex.get("pid") or 0)
            ex_title = str(ex.get("title") or "")
            if ex_pid > 0 and ex_pid == best_pid and ex_title and ex_title == best_title:
                ex_geom = ex.get("geometry")
                if not target_geom or not ex_geom or len(ex_geom) != 4:
                    return None
                if (
                    abs(best_bounds[2] - int(ex_geom[2])) <= 64
                    and abs(best_bounds[3] - int(ex_geom[3])) <= 64
                ):
                    return None

        return best_win


def _get_extents_screen(acc: Any) -> list[int]:
    try:
        comp = acc.get_component_iface()
        if comp is None:
            return [0, 0, 0, 0]
        rect = comp.get_extents(Atspi.CoordType.SCREEN)
        return [int(rect.x), int(rect.y), int(rect.width), int(rect.height)]
    except Exception:
        return [0, 0, 0, 0]


def _extract_key_states(acc: Any) -> list[str]:
    if not ATSPI_AVAILABLE:
        return []
    interesting = (
        (Atspi.StateType.FOCUSED, "focused"),
        (Atspi.StateType.CHECKED, "checked"),
        (Atspi.StateType.SELECTED, "selected"),
        (Atspi.StateType.EXPANDED, "expanded"),
        (Atspi.StateType.EDITABLE, "editable"),
        (Atspi.StateType.ENABLED, "enabled"),
    )
    out: list[str] = []
    try:
        sset = acc.get_state_set()
        if sset is None:
            return out
        for st, label in interesting:
            if sset.contains(st):
                out.append(label)
    except Exception:
        pass
    return out


def _extract_actions(acc: Any) -> list[str]:
    out: list[str] = []
    try:
        a = acc.get_action_iface()
        if a is None:
            return out
        for i in range(a.get_n_actions()):
            nm = a.get_action_name(i)
            if nm:
                out.append(nm)
    except Exception:
        pass
    return out


def _extract_safe_text(acc: Any, role_name: str) -> str:
    if role_name in PASSWORD_ROLE_NAMES:
        return ""
    try:
        t = acc.get_text_iface()
        if t is None:
            return ""
        n = min(t.get_character_count(), 120)
        if n <= 0:
            return ""
        return t.get_text(0, n) or ""
    except Exception:
        return ""


def _compute_snapshot_diff(prev: SnapshotRecord, curr: SnapshotRecord) -> dict[str, Any]:
    prev_sigs = {ref: n.signature() for ref, n in prev.nodes_by_ref.items()}
    curr_sigs = {ref: n.signature() for ref, n in curr.nodes_by_ref.items()}

    added = [
        curr.nodes_by_ref[ref].to_compact_dict()
        for ref in curr_sigs
        if ref not in prev_sigs
    ]
    changed = [
        curr.nodes_by_ref[ref].to_compact_dict()
        for ref in curr_sigs
        if ref in prev_sigs and curr_sigs[ref] != prev_sigs[ref]
    ]
    removed = [ref for ref in prev_sigs if ref not in curr_sigs]
    return {
        "added": added,
        "changed": changed,
        "removed": removed,
    }
