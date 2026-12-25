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
    som = cap.capture_png_b64(303, overlay_som=True, snapshot=svc.get_latest_snapshot(303))
    zoom = cap.capture_png_b64(303, crop={"x": 90, "y": 110, "width": 120, "height": 60})

    assert plain["width"] == 800 and plain["height"] == 600
    assert som["data_base64"] != plain["data_base64"]  # SoM overlay drew bounding box & label
    assert zoom["width"] == 120 and zoom["height"] == 60

    img = Image.open(io.BytesIO(base64.b64decode(zoom["data_base64"])))
    assert img.size == (120, 60)
