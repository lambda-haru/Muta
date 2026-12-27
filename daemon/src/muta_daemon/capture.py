"""Pluggable window capture, crop/zoom, and Set-of-Mark (SoM) overlay renderer.

Backends:
1. CompositorMemfdBackend (Step 3.4): Zero-copy RGBA capture via Layer 1/2 D-Bus UNIX FD.
2. FallbackMockBackend (Step 1-2): Placeholder/test image generator so MCP vision tools
   and SoM overlays are fully testable before Mutter memfd capture is wired up.
"""

from __future__ import annotations

import base64
import io
import mmap
import os
from dataclasses import dataclass
from typing import Literal, Protocol

from PIL import Image, ImageDraw

from .a11y import INTERACTIVE_ROLES, SnapshotRecord
from .errors import ERR_INVALID_ARGUMENT, MutaError


@dataclass
class RawFrame:
    image: Image.Image
    width: int
    height: int
    source: str


class CaptureBackend(Protocol):
    def capture(self, window_id: int, crop: dict | None = None) -> RawFrame: ...


class FallbackMockCaptureBackend:
    """Deterministic placeholder capture backend for Step 1-2 prototyping and tests."""

    def __init__(self, width: int = 800, height: int = 600) -> None:
        self.width = width
        self.height = height

    def capture(self, window_id: int, crop: dict | None = None) -> RawFrame:
        img = Image.new("RGBA", (self.width, self.height), (28, 32, 40, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([4, 4, self.width - 5, self.height - 5], outline=(90, 160, 255, 255), width=2)
        draw.text((16, 16), f"Muta Fallback Capture (window_id={window_id})", fill=(230, 236, 245, 255))
        draw.text(
            (16, 40),
            "Step 1-2 placeholder (switches to Mutter memfd zero-copy in Step 3.4)",
            fill=(150, 170, 195, 255),
        )
        if crop:
            img = _crop_image(img, crop)
        return RawFrame(image=img, width=img.width, height=img.height, source="fallback_mock")


def decode_memfd_rgba(fd: int, width: int, height: int, stride: int) -> Image.Image:
    """Decode raw RGBA pixels from a Mutter memfd UNIX FD into a PIL Image."""
    size = stride * height
    try:
        with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as mm:
            raw = bytes(mm[:size])
        return Image.frombuffer("RGBA", (width, height), raw, "raw", "RGBA", stride, 1).copy()
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _crop_image(img: Image.Image, crop: dict) -> Image.Image:
    x = int(crop.get("x", 0))
    y = int(crop.get("y", 0))
    w = int(crop.get("width", img.width - x))
    h = int(crop.get("height", img.height - y))
    if w <= 0 or h <= 0:
        raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid crop dimensions: width={w}, height={h}")
    x0 = max(0, min(x, img.width - 1))
    y0 = max(0, min(y, img.height - 1))
    x1 = max(x0 + 1, min(x + w, img.width))
    y1 = max(y0 + 1, min(y + h, img.height))
    return img.crop((x0, y0, x1, y1))


def apply_som_overlay(
    img: Image.Image,
    snapshot: SnapshotRecord | None,
    *,
    logical_size: tuple[int, int] | None = None,
) -> Image.Image:
    """Draw Set-of-Mark (SoM) bounding boxes and `ref` labels over interactive A11y nodes."""
    if snapshot is None or not snapshot.nodes_by_ref:
        return img

    out = img.copy()
    draw = ImageDraw.Draw(out)
    sx = (img.width / logical_size[0]) if (logical_size and logical_size[0] > 0) else 1.0
    sy = (img.height / logical_size[1]) if (logical_size and logical_size[1] > 0) else 1.0

    for ref, node in snapshot.nodes_by_ref.items():
        if node.role.lower() not in INTERACTIVE_ROLES and not node.actions:
            continue
        x, y, w, h = node.bounds
        if w <= 1 or h <= 1:
            continue
        x0 = int(round(x * sx))
        y0 = int(round(y * sy))
        x1 = int(round((x + w) * sx))
        y1 = int(round((y + h) * sy))
        draw.rectangle([x0, y0, x1, y1], outline=(255, 95, 64, 255), width=2)
        tag_w = max(24, len(ref) * 7 + 6)
        tag_h = 14
        ty0 = max(0, y0 - tag_h)
        draw.rectangle([x0, ty0, x0 + tag_w, ty0 + tag_h], fill=(255, 95, 64, 235))
        draw.text((x0 + 3, ty0 + 2), ref, fill=(255, 255, 255, 255))

    return out


class CaptureService:
    """High-level capture service handling PNG encoding, zoom, and SoM overlays."""

    def __init__(self, backend: CaptureBackend | None = None) -> None:
        self.backend: CaptureBackend = backend or FallbackMockCaptureBackend()

    def set_backend(self, backend: CaptureBackend) -> None:
        self.backend = backend

    def capture_png_b64(
        self,
        window_id: int,
        *,
        crop: dict | None = None,
        overlay_som: bool = False,
        snapshot: SnapshotRecord | None = None,
        logical_size: tuple[int, int] | None = None,
        image_format: Literal["jpeg", "png"] | None = None,
        jpeg_quality: int = 80,
    ) -> dict:
        crop_rect: dict | None = None
        fmt_override: str | None = None
        if crop:
            raw_fmt = str(crop.get("format", "")).strip().lower()
            if raw_fmt in ("jpeg", "jpg", "png"):
                fmt_override = "jpeg" if raw_fmt == "jpg" else raw_fmt
            if any(k in crop for k in ("x", "y", "width", "height")):
                crop_rect = {k: crop[k] for k in ("x", "y", "width", "height") if k in crop}

        frame = self.backend.capture(window_id, crop=crop_rect)
        img = frame.image
        if overlay_som and crop_rect is None:
            img = apply_som_overlay(img, snapshot, logical_size=logical_size)

        chosen_fmt = image_format or fmt_override or ("png" if crop_rect is not None else "jpeg")
        buf = io.BytesIO()
        if chosen_fmt == "jpeg":
            rgb = img.convert("RGB") if img.mode != "RGB" else img
            rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
            mime = "image/jpeg"
        else:
            img.save(buf, format="PNG", compress_level=1)
            mime = "image/png"

        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        out: dict = {
            "window_id": window_id,
            "width": img.width,
            "height": img.height,
            "source": frame.source,
            "mime_type": mime,
            "data_base64": b64,
        }
        if crop_rect and crop_rect.get("width") and crop_rect.get("height"):
            cw = max(1, int(crop_rect["width"]))
            ch = max(1, int(crop_rect["height"]))
            out["logical_width"] = cw
            out["logical_height"] = ch
            out["scale_x"] = round(img.width / cw, 4)
            out["scale_y"] = round(img.height / ch, 4)
        elif logical_size and logical_size[0] > 0 and logical_size[1] > 0:
            out["logical_width"] = logical_size[0]
            out["logical_height"] = logical_size[1]
            out["scale_x"] = round(img.width / logical_size[0], 4)
            out["scale_y"] = round(img.height / logical_size[1], 4)
        return out
