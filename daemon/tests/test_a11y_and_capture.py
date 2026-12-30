"""Tests for AT-SPI2 snapshot filtering, diffing, stale checks, and SoM capture."""

from __future__ import annotations

import base64
import io
import json

import pytest
from PIL import Image

from muta_daemon.a11y import A11yNode, A11yService
from muta_daemon.capture import CaptureService, FallbackMockCaptureBackend
from muta_daemon.errors import ERR_STALE_SNAPSHOT, MutaError


def test_password_nodes_redacted_and_diffing() -> None:
    svc = A11yService()
    tree1 = A11yNode(
        ref="e1",
        role="frame",
        name="Login",
        bounds=[0, 0, 800, 600],
        children=[
            A11yNode(ref="e2", role="text", name="Username", bounds=[40, 80, 200, 32], text_preview="alice"),
            A11yNode(ref="e3", role="password text", name="Password", bounds=[40, 130, 200, 32], text_preview="s3cr3t"),
            A11yNode(ref="e4", role="push button", name="Sign In", bounds=[40, 180, 100, 36], actions=["click"]),
        ],
    )
    snap1, raw1, _ = svc.build_snapshot_from_nodes(101, tree1)
    data1 = json.loads(raw1)
    assert data1["fallback_to_vision"] is False
    # Password node MUST NOT appear anywhere in serialized output
    assert "s3cr3t" not in raw1
    assert "password text" not in raw1
    assert data1["node_count"] == 3  # e1, e2, e4 only

    # Build updated tree and request diff_from=snap1
    tree2 = A11yNode(
        ref="e1",
        role="frame",
        name="Login",
        bounds=[0, 0, 800, 600],
        children=[
            A11yNode(ref="e2", role="text", name="Username", bounds=[40, 80, 200, 32], text_preview="bob"),
            A11yNode(ref="e4", role="push button", name="Sign In", bounds=[40, 180, 100, 36], actions=["click"]),
            A11yNode(ref="e5", role="label", name="Invalid credentials", bounds=[40, 230, 200, 24]),
        ],
    )
    snap2, raw2, _ = svc.build_snapshot_from_nodes(101, tree2, diff_from=snap1)
    data2 = json.loads(raw2)
    assert data2["diff_from"] == snap1
    assert any(n["ref"] == "e2" and n["text"] == "bob" for n in data2["diff"]["changed"])
    assert any(n["ref"] == "e5" for n in data2["diff"]["added"])

    # Using old snapshot_id MUST raise ERR_STALE_SNAPSHOT
    with pytest.raises(MutaError) as exc:
        svc.invoke_action(101, snap1, "e4", "click")
    assert exc.value.code == ERR_STALE_SNAPSHOT

    # Latest snapshot ref bounds work
    assert svc.get_ref_bounds(101, snap2, "e4") == [40, 180, 100, 36]


def test_empty_tree_triggers_vision_fallback() -> None:
    svc = A11yService()
    _, raw, _ = svc.build_snapshot_from_nodes(202, A11yNode(ref="e1", role="frame", name="CanvasApp", bounds=[0, 0, 800, 600]))
    data = json.loads(raw)
    assert data["fallback_to_vision"] is True


def test_capture_zoom_and_som_overlay() -> None:
    svc = A11yService()
    tree = A11yNode(
        ref="e1",
        role="frame",
        name="App",
        bounds=[0, 0, 800, 600],
        children=[
            A11yNode(ref="e2", role="push button", name="Run", bounds=[100, 120, 80, 30], actions=["click"]),
        ],
    )
    svc.build_snapshot_from_nodes(303, tree)

    cap = CaptureService(FallbackMockCaptureBackend(800, 600))
    plain = cap.capture_png_b64(303, overlay_som=False)
    plain_png = cap.capture_png_b64(303, overlay_som=False, image_format="png")
    som = cap.capture_png_b64(303, overlay_som=True, snapshot=svc.get_latest_snapshot(303))
    zoom = cap.capture_png_b64(303, crop={"x": 90, "y": 110, "width": 120, "height": 60})

    assert plain["width"] == 800 and plain["height"] == 600
    assert plain["mime_type"] == "image/jpeg"
    assert plain_png["mime_type"] == "image/png"
    assert som["mime_type"] == "image/jpeg"
    assert som["data_base64"] != plain["data_base64"]  # SoM overlay drew bounding box & label
    assert zoom["width"] == 120 and zoom["height"] == 60
    assert zoom["mime_type"] == "image/png"

    img = Image.open(io.BytesIO(base64.b64decode(zoom["data_base64"])))
    assert img.size == (120, 60)


def test_structural_container_pruning_skips_ipc_and_redacts_passwords() -> None:
    """Nameless layout containers skip expensive AT-SPI2 IPCs and splice children directly."""

    class _Rect:
        def __init__(self, x: int, y: int, w: int, h: int) -> None:
            self.x, self.y, self.width, self.height = x, y, w, h

    class _Comp:
        def __init__(self, rect: _Rect) -> None:
            self._r = rect

        def get_extents(self, _coord: int) -> _Rect:
            return self._r

    class _FakeAcc:
        def __init__(self, role: str, name: str, rect: tuple[int, int, int, int], children: list[_FakeAcc] | None = None):
            self._role = role
            self._name = name
            self._rect = _Rect(*rect)
            self._children = children or []
            self.ipc_calls = 0

        def get_role(self) -> int:
            return 0

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeAcc:
            return self._children[idx]

        def get_component_iface(self) -> _Comp:
            self.ipc_calls += 1
            return _Comp(self._rect)

        def get_state_set(self):
            self.ipc_calls += 1
            return None

        def get_action_iface(self):
            self.ipc_calls += 1
            return None

        def get_text_iface(self):
            self.ipc_calls += 1
            return None

    btn = _FakeAcc("push button", "Sort", (110, 120, 80, 30))
    pw = _FakeAcc("password text", "Secret", (110, 160, 80, 30))
    filler = _FakeAcc("filler", "", (100, 100, 300, 200), [btn, pw])
    panel = _FakeAcc("panel", "", (100, 100, 300, 200), [filler])
    frame = _FakeAcc("frame", "Files", (100, 100, 800, 600), [panel])

    svc = A11yService()
    _, raw, truncated = svc.snapshot_from_accessible(404, frame)
    assert truncated is False
    data = json.loads(raw)

    # filler & panel skipped all 4 IPC getters and were spliced out
    assert filler.ipc_calls == 0
    assert panel.ipc_calls == 0
    # Password node was redacted even inside spliced containers
    assert "Secret" not in raw
    assert "password text" not in raw
    # Only frame (e1) and spliced button (e2) remain
    assert data["node_count"] == 2
    assert data["tree"]["children"][0]["name"] == "Sort"
    assert data["tree"]["children"][0]["bounds"] == [10, 20, 80, 30]


def test_read_text_from_accessible_full_text_and_password_redaction() -> None:
    """read_text_from_accessible extracts >120-char text verbatim while redacting passwords."""

    class _FakeText:
        def __init__(self, content: str) -> None:
            self._content = content

        def get_character_count(self) -> int:
            return len(self._content)

        def get_text(self, start: int, end: int) -> str:
            return self._content[start:end]

    class _FakeAcc:
        def __init__(
            self,
            role: str,
            name: str,
            text: str = "",
            children: list[_FakeAcc] | None = None,
        ) -> None:
            self._role = role
            self._name = name
            self._text = text
            self._children = children or []

        def get_role(self) -> int:
            return 0

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeAcc:
            return self._children[idx]

        def get_text_iface(self):
            return _FakeText(self._text) if self._text else None

    long_latex = "\\begin{frame}{数理工学}\n" + ("$x^2 + y^2 = r^2$ " * 25) + "\n\\end{frame}"
    assert len(long_latex) > 400

    doc = _FakeAcc("document text", "Editor", text=long_latex)
    pw = _FakeAcc("password text", "API Token", text="super-secret-token-999")
    placeholder_box = _FakeAcc("panel", "", text="\ufffc\ufffc", children=[doc, pw])
    lbl = _FakeAcc("label", "Status: Ready")
    frame = _FakeAcc("frame", "App", children=[placeholder_box, lbl])

    svc = A11yService()
    full = svc.read_text_from_accessible(frame, max_chars=4000)
    assert full["fallback_to_copy_or_vision"] is False
    assert full["truncated"] is False
    assert long_latex in full["text"]
    assert "Status: Ready" in full["text"]
    assert "super-secret-token-999" not in full["text"]
    assert "\ufffc" not in full["text"]

    # Truncation cap works cleanly
    capped = svc.read_text_from_accessible(frame, max_chars=80)
    assert capped["truncated"] is True
    assert capped["char_count"] <= 80

    # Synthetic snapshot ref reading works
    root = A11yNode(
        ref="e1",
        role="frame",
        name="Doc",
        bounds=[0, 0, 600, 400],
        children=[
            A11yNode(ref="e2", role="text", name="Body", bounds=[0, 0, 500, 300], text_preview=long_latex),
            A11yNode(ref="e3", role="password text", name="PW", bounds=[0, 0, 100, 20], text_preview="hidden"),
        ],
    )
    sid, _, _ = svc.build_snapshot_from_nodes(505, root)
    by_ref = svc.read_window_text(505, snapshot_id=sid, ref_id="e2")
    assert by_ref["text"] == long_latex
    assert "hidden" not in by_ref["text"]

