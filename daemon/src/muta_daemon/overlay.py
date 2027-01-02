"""Validation, image/SVG sanitization, and fallback state for AI window overlays.

All coordinates are logical window-relative pixels with (0, 0) at the target
window's top-left frame corner (matching `desktop_capture_window` and
`desktop_pointer_action`).
"""

from __future__ import annotations

import base64
import io
import math
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .errors import ERR_INVALID_ARGUMENT, ERR_PERMISSION_DENIED, MutaError

MAX_OVERLAY_ITEMS_PER_WINDOW = 64
MAX_TEXT_CHARS = 4000
MAX_LABEL_CHARS = 240
MAX_SVG_BYTES = 256 * 1024
MAX_RAW_IMAGE_BYTES = 8 * 1024 * 1024
MAX_NORMALIZED_PNG_BYTES = 2 * 1024 * 1024
MAX_IMAGE_DIM_PX = 2048
MAX_TTL_MS = 3_600_000  # 1 hour
MAX_POLYLINE_POINTS = 256

VALID_ITEM_TYPES = frozenset({"text", "image", "rect", "circle", "ellipse", "arrow", "line"})
VALID_ANCHORS = frozenset({"top_left", "top_right", "bottom_left", "bottom_right", "center"})
VALID_ALIGNS = frozenset({"left", "center", "right"})
VALID_FITS = frozenset({"contain", "cover", "fill"})

_NAMED_COLORS: dict[str, tuple[float, float, float, float]] = {
    "transparent": (0.0, 0.0, 0.0, 0.0),
    "none": (0.0, 0.0, 0.0, 0.0),
    "white": (1.0, 1.0, 1.0, 1.0),
    "black": (0.0, 0.0, 0.0, 1.0),
    "red": (0.878, 0.106, 0.141, 1.0),
    "green": (0.180, 0.761, 0.494, 1.0),
    "blue": (0.208, 0.518, 0.894, 1.0),
    "yellow": (0.965, 0.827, 0.176, 1.0),
    "orange": (1.0, 0.471, 0.0, 1.0),
    "purple": (0.569, 0.255, 0.675, 1.0),
    "magenta": (0.863, 0.541, 0.867, 1.0),
    "pink": (0.965, 0.380, 0.318, 1.0),
    "cyan": (0.200, 0.820, 0.478, 1.0),
    "teal": (0.129, 0.565, 0.643, 1.0),
    "gray": (0.467, 0.463, 0.482, 1.0),
    "grey": (0.467, 0.463, 0.482, 1.0),
    "lime": (0.200, 0.820, 0.478, 1.0),
    "gold": (0.898, 0.647, 0.039, 1.0),
}

_RGBA_RE = re.compile(
    r"^rgba?\(\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*([0-9]+(?:\.[0-9]+)?)"
    r"(?:\s*,\s*([0-9]+(?:\.[0-9]+)?))?\s*\)$",
    re.IGNORECASE,
)

_DATA_URI_RE = re.compile(
    r"^data:(image/[a-zA-Z0-9.+-]+)(?:;charset=[^;,]+)?;base64,(.+)$",
    re.IGNORECASE | re.DOTALL,
)

_DISALLOWED_SVG_TAGS = frozenset({
    "script",
    "foreignobject",
    "iframe",
    "object",
    "embed",
    "applet",
    "audio",
    "video",
    "canvas",
    "meta",
    "link",
    "base",
})

_EXTERNAL_URI_RE = re.compile(r"^\s*(?:https?:|file:|ftp:|javascript:|vbscript:|//)", re.IGNORECASE)
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)
_CSS_IMPORT_RE = re.compile(r"@import\b", re.IGNORECASE)
_DOCTYPE_OR_ENTITY_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

PathValidator = Callable[[Path], None]


def _finite_float(val: Any, name: str, *, default: float | None = None, lo: float = -100_000.0, hi: float = 100_000.0) -> float:
    if val is None:
        if default is not None:
            return default
        raise MutaError(ERR_INVALID_ARGUMENT, f"Missing required numeric field '{name}'")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise MutaError(ERR_INVALID_ARGUMENT, f"Field '{name}' must be a number") from exc
    if not math.isfinite(num):
        raise MutaError(ERR_INVALID_ARGUMENT, f"Field '{name}' must be finite")
    return max(lo, min(hi, num))


def parse_color_rgba(value: Any, *, default: list[float] | None = None) -> list[float] | None:
    """Parse hex (#RGB/#RGBA/#RRGGBB/#RRGGBBAA), rgb()/rgba(), or named CSS color into [r,g,b,a] floats (0..1)."""
    if value is None:
        return list(default) if default is not None else None
    if isinstance(value, (list, tuple)) and len(value) in (3, 4):
        nums = [float(x) for x in value]
        if any(not math.isfinite(x) for x in nums):
            raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid color array: {value!r}")
        scale = 255.0 if any(x > 1.0 for x in nums[:3]) else 1.0
        r = max(0.0, min(1.0, nums[0] / scale))
        g = max(0.0, min(1.0, nums[1] / scale))
        b = max(0.0, min(1.0, nums[2] / scale))
        a = max(0.0, min(1.0, nums[3] if len(nums) == 4 else 1.0))
        return [round(r, 4), round(g, 4), round(b, 4), round(a, 4)]

    s = str(value).strip()
    if not s:
        return None
    low = s.lower()
    if low in _NAMED_COLORS:
        r, g, b, a = _NAMED_COLORS[low]
        return None if a == 0.0 and low in ("transparent", "none") else [r, g, b, a]

    if low.startswith("#"):
        hx = low[1:]
        try:
            if len(hx) == 3:
                r, g, b = (int(c * 2, 16) / 255.0 for c in hx)
                return [round(r, 4), round(g, 4), round(b, 4), 1.0]
            if len(hx) == 4:
                r, g, b, a = (int(c * 2, 16) / 255.0 for c in hx)
                return [round(r, 4), round(g, 4), round(b, 4), round(a, 4)]
            if len(hx) == 6:
                r = int(hx[0:2], 16) / 255.0
                g = int(hx[2:4], 16) / 255.0
                b = int(hx[4:6], 16) / 255.0
                return [round(r, 4), round(g, 4), round(b, 4), 1.0]
            if len(hx) == 8:
                r = int(hx[0:2], 16) / 255.0
                g = int(hx[2:4], 16) / 255.0
                b = int(hx[4:6], 16) / 255.0
                a = int(hx[6:8], 16) / 255.0
                return [round(r, 4), round(g, 4), round(b, 4), round(a, 4)]
        except ValueError as exc:
            raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid hex color: {value!r}") from exc

    m = _RGBA_RE.match(s)
    if m:
        r = max(0.0, min(1.0, float(m.group(1)) / 255.0))
        g = max(0.0, min(1.0, float(m.group(2)) / 255.0))
        b = max(0.0, min(1.0, float(m.group(3)) / 255.0))
        a = max(0.0, min(1.0, float(m.group(4)))) if m.group(4) is not None else 1.0
        return [round(r, 4), round(g, 4), round(b, 4), round(a, 4)]

    raise MutaError(ERR_INVALID_ARGUMENT, f"Unsupported color value: {value!r}")


def _local_xml_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _is_safe_svg_uri(uri: str) -> bool:
    u = uri.strip()
    if not u or u.startswith("#"):
        return True
    if _EXTERNAL_URI_RE.match(u):
        return False
    low = u.lower()
    if low.startswith("data:image/png;base64,") or low.startswith("data:image/jpeg;base64,"):
        return True
    return False


def _parse_svg_length(raw: str | None) -> float | None:
    if not raw:
        return None
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(px)?\s*$", str(raw).strip(), re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    return val if math.isfinite(val) and val > 0 else None


def sanitize_svg(svg_text: str) -> tuple[str, int, int]:
    """Validate and sanitize raw SVG markup, preventing XXE, scripts, and external resource fetches.

    Returns `(sanitized_svg_xml, natural_width, natural_height)`.
    """
    raw = (svg_text or "").strip()
    if not raw:
        raise MutaError(ERR_INVALID_ARGUMENT, "SVG markup must not be empty")
    raw_bytes = raw.encode("utf-8")
    if len(raw_bytes) > MAX_SVG_BYTES:
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            f"SVG markup exceeds maximum size ({len(raw_bytes)} > {MAX_SVG_BYTES} bytes)",
        )
    if _DOCTYPE_OR_ENTITY_RE.search(raw):
        raise MutaError(ERR_INVALID_ARGUMENT, "SVG DOCTYPE / ENTITY declarations are not allowed")

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid SVG XML: {exc}") from exc

    if _local_xml_name(root.tag) != "svg":
        raise MutaError(ERR_INVALID_ARGUMENT, "SVG document root element must be <svg>")

    MAX_SVG_ELEMENTS = 2048
    MAX_SVG_USE_ELEMENTS = 32
    MAX_SVG_USE_DEPTH = 3

    elem_count = 0
    use_count = 0
    id_to_elem: dict[str, ET.Element] = {}

    def _extract_local_href(el: ET.Element) -> str | None:
        for k, v in el.attrib.items():
            if _local_xml_name(k) == "href":
                s = str(v).strip()
                if s.startswith("#") and len(s) > 1:
                    return s[1:]
        return None

    def _check_element(elem: ET.Element) -> None:
        nonlocal elem_count, use_count
        elem_count += 1
        if elem_count > MAX_SVG_ELEMENTS:
            raise MutaError(
                ERR_INVALID_ARGUMENT,
                f"SVG element count exceeds maximum ({MAX_SVG_ELEMENTS})",
            )
        tag_name = _local_xml_name(elem.tag)
        if tag_name in _DISALLOWED_SVG_TAGS:
            raise MutaError(ERR_INVALID_ARGUMENT, f"Disallowed SVG element <{tag_name}>")
        if tag_name == "use":
            use_count += 1
            if use_count > MAX_SVG_USE_ELEMENTS:
                raise MutaError(
                    ERR_INVALID_ARGUMENT,
                    f"SVG <use> count exceeds maximum ({MAX_SVG_USE_ELEMENTS})",
                )
        elem_id = elem.attrib.get("id")
        if elem_id:
            id_to_elem[str(elem_id).strip()] = elem

        if tag_name == "style":
            if len(elem) > 0:
                raise MutaError(
                    ERR_INVALID_ARGUMENT,
                    "Nested XML elements inside SVG <style> are not allowed",
                )
            full_css = "".join(elem.itertext())
            if _CSS_IMPORT_RE.search(full_css):
                raise MutaError(ERR_INVALID_ARGUMENT, "CSS @import is not allowed inside SVG")
            for _, ref in _CSS_URL_RE.findall(full_css):
                if not _is_safe_svg_uri(ref):
                    raise MutaError(ERR_INVALID_ARGUMENT, f"External CSS url() not allowed in SVG: {ref!r}")

        for attr_name in list(elem.attrib.keys()):
            local_attr = _local_xml_name(attr_name)
            attr_val = str(elem.attrib[attr_name])
            if local_attr.startswith("on"):
                raise MutaError(ERR_INVALID_ARGUMENT, f"Disallowed SVG event attribute '{local_attr}'")
            if local_attr in ("href", "src", "action", "formaction"):
                if not _is_safe_svg_uri(attr_val):
                    raise MutaError(ERR_INVALID_ARGUMENT, f"External URI not allowed in SVG {local_attr}: {attr_val!r}")
            if local_attr == "style":
                if _CSS_IMPORT_RE.search(attr_val):
                    raise MutaError(ERR_INVALID_ARGUMENT, "CSS @import is not allowed in SVG style")
                for _, ref in _CSS_URL_RE.findall(attr_val):
                    if not _is_safe_svg_uri(ref):
                        raise MutaError(ERR_INVALID_ARGUMENT, f"External url() not allowed in SVG style: {ref!r}")
            elif "url(" in attr_val.lower():
                for _, ref in _CSS_URL_RE.findall(attr_val):
                    if not _is_safe_svg_uri(ref):
                        raise MutaError(ERR_INVALID_ARGUMENT, f"External url() not allowed in SVG attribute '{local_attr}'")

        for child in elem:
            _check_element(child)

    _check_element(root)

    # SEC-23: Prevent exponential SVG `<use>` expansion ("SVG Billion Laughs" DoS in librsvg)
    if use_count > 0:
        def _measure_use_depth(el: ET.Element, visiting: set[int]) -> int:
            eid = id(el)
            if eid in visiting:
                raise MutaError(ERR_INVALID_ARGUMENT, "Cyclic SVG <use> reference is not allowed")
            next_visiting = visiting | {eid}
            max_d = 0
            if _local_xml_name(el.tag) == "use":
                target_id = _extract_local_href(el)
                target_el = id_to_elem.get(target_id) if target_id else None
                if target_el is not None:
                    d = 1 + _measure_use_depth(target_el, next_visiting)
                    if d > MAX_SVG_USE_DEPTH:
                        raise MutaError(
                            ERR_INVALID_ARGUMENT,
                            f"SVG <use> nesting depth exceeds maximum ({MAX_SVG_USE_DEPTH})",
                        )
                    max_d = max(max_d, d)
            for ch in el:
                max_d = max(max_d, _measure_use_depth(ch, next_visiting))
            return max_d

        _measure_use_depth(root, set())

    # Infer natural dimensions from width/height or viewBox
    nat_w = _parse_svg_length(root.attrib.get("width"))
    nat_h = _parse_svg_length(root.attrib.get("height"))
    vb = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    if (nat_w is None or nat_h is None) and vb:
        parts = re.split(r"[\s,]+", vb.strip())
        if len(parts) == 4:
            try:
                vb_w = float(parts[2])
                vb_h = float(parts[3])
                if vb_w > 0 and vb_h > 0:
                    if nat_w is None:
                        nat_w = vb_w
                    if nat_h is None:
                        nat_h = vb_h
            except ValueError:
                pass
    final_w = max(1, min(MAX_IMAGE_DIM_PX, int(round(nat_w or 240.0))))
    final_h = max(1, min(MAX_IMAGE_DIM_PX, int(round(nat_h or 160.0))))

    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    serialized = ET.tostring(root, encoding="unicode")
    return serialized, final_w, final_h


def _normalize_raster_bytes_to_png(raw_bytes: bytes) -> tuple[str, int, int]:
    """Decode any Pillow-supported raster image and return `(png_base64, width, height)`."""
    from PIL import Image, UnidentifiedImageError

    if len(raw_bytes) > MAX_RAW_IMAGE_BYTES:
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            f"Image exceeds maximum raw size ({len(raw_bytes)} > {MAX_RAW_IMAGE_BYTES} bytes)",
        )
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            rgba = img.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid or unsupported image data: {exc}") from exc

    w, h = rgba.size
    if w <= 0 or h <= 0:
        raise MutaError(ERR_INVALID_ARGUMENT, "Image has zero dimensions")
    if w > MAX_IMAGE_DIM_PX or h > MAX_IMAGE_DIM_PX:
        scale = min(MAX_IMAGE_DIM_PX / w, MAX_IMAGE_DIM_PX / h)
        w = max(1, int(round(w * scale)))
        h = max(1, int(round(h * scale)))
        rgba = rgba.resize((w, h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    rgba.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()
    if len(png_bytes) > MAX_NORMALIZED_PNG_BYTES:
        # Downscale cleanly if a dense high-res image still exceeds the PNG cap
        while len(png_bytes) > MAX_NORMALIZED_PNG_BYTES and max(w, h) > 256:
            w = max(1, int(w * 0.75))
            h = max(1, int(h * 0.75))
            rgba = rgba.resize((w, h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgba.save(buf, format="PNG", optimize=True)
            png_bytes = buf.getvalue()
        if len(png_bytes) > MAX_NORMALIZED_PNG_BYTES:
            raise MutaError(ERR_INVALID_ARGUMENT, "Normalized PNG image exceeds maximum payload size")

    return base64.b64encode(png_bytes).decode("ascii"), w, h


def _resolve_image_item(
    item: dict[str, Any],
    *,
    path_validator: PathValidator | None = None,
) -> dict[str, Any]:
    svg_raw = item.get("svg")
    b64_raw = item.get("image_base64") or item.get("data_base64")
    path_raw = item.get("image_path") or item.get("path")

    sources = sum(1 for v in (svg_raw, b64_raw, path_raw) if isinstance(v, str) and v.strip())
    if sources == 0:
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            "Image overlay item requires one of 'svg', 'image_base64', or 'image_path'",
        )
    if sources > 1:
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            "Provide only one of 'svg', 'image_base64', or 'image_path' per image item",
        )

    image_kind: str
    payload: str
    nat_w: int
    nat_h: int

    if isinstance(svg_raw, str) and svg_raw.strip():
        payload, nat_w, nat_h = sanitize_svg(svg_raw)
        image_kind = "svg"
    elif isinstance(b64_raw, str) and b64_raw.strip():
        raw_s = b64_raw.strip()
        mime_hint = ""
        m = _DATA_URI_RE.match(raw_s)
        if m:
            mime_hint = m.group(1).lower()
            raw_s = m.group(2).strip()
        try:
            decoded = base64.b64decode(raw_s, validate=False)
        except Exception as exc:
            raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid base64 image data: {exc}") from exc
        if not decoded:
            raise MutaError(ERR_INVALID_ARGUMENT, "Decoded image data is empty")
        if mime_hint == "image/svg+xml" or decoded.lstrip().startswith((b"<svg", b"<?xml")):
            try:
                svg_str = decoded.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise MutaError(ERR_INVALID_ARGUMENT, "SVG base64 payload is not valid UTF-8") from exc
            payload, nat_w, nat_h = sanitize_svg(svg_str)
            image_kind = "svg"
        else:
            payload, nat_w, nat_h = _normalize_raster_bytes_to_png(decoded)
            image_kind = "png_base64"
    else:
        assert isinstance(path_raw, str)
        expanded = Path(os.path.expanduser(path_raw.strip())).resolve(strict=False)
        if path_validator is not None:
            path_validator(expanded)
        if not expanded.is_file():
            raise MutaError(ERR_INVALID_ARGUMENT, f"Image file not found: {expanded}")
        try:
            size = expanded.stat().st_size
        except OSError as exc:
            raise MutaError(ERR_PERMISSION_DENIED, f"Cannot stat image file: {exc}") from exc
        if size > MAX_RAW_IMAGE_BYTES:
            raise MutaError(
                ERR_INVALID_ARGUMENT,
                f"Image file exceeds maximum size ({size} > {MAX_RAW_IMAGE_BYTES} bytes)",
            )
        try:
            raw_bytes = expanded.read_bytes()
        except OSError as exc:
            raise MutaError(ERR_PERMISSION_DENIED, f"Cannot read image file: {exc}") from exc

        if expanded.suffix.lower() == ".svg" or raw_bytes.lstrip().startswith((b"<svg", b"<?xml")):
            try:
                svg_str = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise MutaError(ERR_INVALID_ARGUMENT, "SVG file is not valid UTF-8") from exc
            payload, nat_w, nat_h = sanitize_svg(svg_str)
            image_kind = "svg"
        else:
            payload, nat_w, nat_h = _normalize_raster_bytes_to_png(raw_bytes)
            image_kind = "png_base64"

    req_w = _finite_float(item.get("width"), "width", default=0.0, lo=0.0, hi=MAX_IMAGE_DIM_PX)
    req_h = _finite_float(item.get("height"), "height", default=0.0, lo=0.0, hi=MAX_IMAGE_DIM_PX)
    if req_w > 0 and req_h > 0:
        dst_w, dst_h = req_w, req_h
    elif req_w > 0:
        dst_w = req_w
        dst_h = max(1.0, round(req_w * (nat_h / max(1, nat_w)), 2))
    elif req_h > 0:
        dst_h = req_h
        dst_w = max(1.0, round(req_h * (nat_w / max(1, nat_h)), 2))
    else:
        dst_w, dst_h = float(nat_w), float(nat_h)

    fit = str(item.get("fit") or "contain").strip().lower()
    if fit not in VALID_FITS:
        raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid image fit '{fit}' (use contain, cover, or fill)")

    border_rgba = parse_color_rgba(item.get("border_color"))
    border_width = _finite_float(item.get("border_width"), "border_width", default=1.5 if border_rgba else 0.0, lo=0.0, hi=32.0)

    out: dict[str, Any] = {
        "x": _finite_float(item.get("x"), "x"),
        "y": _finite_float(item.get("y"), "y"),
        "width": dst_w,
        "height": dst_h,
        "natural_width": nat_w,
        "natural_height": nat_h,
        "image_kind": image_kind,
        "fit": fit,
        "border_radius": _finite_float(item.get("border_radius"), "border_radius", default=0.0, lo=0.0, hi=256.0),
        "bg_rgba": parse_color_rgba(item.get("bg_color")),
        "border_rgba": border_rgba,
        "border_width": border_width,
    }
    if image_kind == "svg":
        out["svg"] = payload
    else:
        out["png_base64"] = payload
    return out


def normalize_overlay_items(
    raw_items: Any,
    *,
    default_ttl_ms: int | None = None,
    path_validator: PathValidator | None = None,
) -> list[dict[str, Any]]:
    """Validate and normalize a list of overlay items into canonical Layer 2 draw specs."""
    if not isinstance(raw_items, list):
        raise MutaError(ERR_INVALID_ARGUMENT, "items must be a list of overlay item objects")
    if len(raw_items) > MAX_OVERLAY_ITEMS_PER_WINDOW:
        raise MutaError(
            ERR_INVALID_ARGUMENT,
            f"Too many overlay items ({len(raw_items)} > {MAX_OVERLAY_ITEMS_PER_WINDOW})",
        )

    eff_default_ttl = 0
    if default_ttl_ms is not None:
        try:
            eff_default_ttl = max(0, min(MAX_TTL_MS, int(default_ttl_ms)))
        except (TypeError, ValueError) as exc:
            raise MutaError(ERR_INVALID_ARGUMENT, "ttl_ms must be an integer") from exc

    normalized: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise MutaError(ERR_INVALID_ARGUMENT, f"items[{idx}] must be an object")

        kind = str(raw.get("type") or "").strip().lower()
        if kind not in VALID_ITEM_TYPES:
            raise MutaError(
                ERR_INVALID_ARGUMENT,
                f"items[{idx}] has unsupported type {kind!r}; expected one of {sorted(VALID_ITEM_TYPES)}",
            )

        raw_id = str(raw.get("id") or "").strip()[:80]
        if not raw_id:
            raw_id = f"ov_{uuid.uuid4().hex[:8]}"
        while raw_id in used_ids:
            raw_id = f"{raw_id}_{idx}"
        used_ids.add(raw_id)

        opacity = _finite_float(raw.get("opacity"), "opacity", default=1.0, lo=0.0, hi=1.0)
        z_index = int(_finite_float(raw.get("z_index"), "z_index", default=0.0, lo=-1000.0, hi=1000.0))
        if "ttl_ms" in raw and raw["ttl_ms"] is not None:
            item_ttl = int(_finite_float(raw.get("ttl_ms"), "ttl_ms", default=0.0, lo=0.0, hi=float(MAX_TTL_MS)))
        else:
            item_ttl = eff_default_ttl

        base: dict[str, Any] = {
            "id": raw_id,
            "type": "circle" if kind == "ellipse" else kind,
            "opacity": opacity,
            "z_index": z_index,
            "ttl_ms": item_ttl,
        }

        if kind == "text":
            text = str(raw.get("text") if raw.get("text") is not None else "")
            if not text.strip():
                raise MutaError(ERR_INVALID_ARGUMENT, f"items[{idx}] text item requires non-empty 'text'")
            if len(text) > MAX_TEXT_CHARS:
                text = text[:MAX_TEXT_CHARS]
            anchor = str(raw.get("anchor") or "top_left").strip().lower()
            if anchor not in VALID_ANCHORS:
                raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid anchor '{anchor}'")
            align = str(raw.get("align") or "left").strip().lower()
            if align not in VALID_ALIGNS:
                raise MutaError(ERR_INVALID_ARGUMENT, f"Invalid align '{align}'")

            has_explicit_bg = "bg_color" in raw
            bg_rgba = (
                parse_color_rgba(raw.get("bg_color"))
                if has_explicit_bg
                else [0.078, 0.094, 0.129, 0.88]
            )
            has_explicit_border = "border_color" in raw
            border_rgba = (
                parse_color_rgba(raw.get("border_color"))
                if has_explicit_border
                else ([0.384, 0.627, 0.918, 0.85] if bg_rgba is not None else None)
            )
            border_width = _finite_float(
                raw.get("border_width"),
                "border_width",
                default=1.5 if border_rgba is not None else 0.0,
                lo=0.0,
                hi=24.0,
            )

            base.update({
                "x": _finite_float(raw.get("x"), "x"),
                "y": _finite_float(raw.get("y"), "y"),
                "text": text,
                "font_size": _finite_float(raw.get("font_size"), "font_size", default=15.0, lo=8.0, hi=120.0),
                "bold": bool(raw.get("bold", False)),
                "italic": bool(raw.get("italic", False)),
                "monospace": bool(raw.get("monospace", False)),
                "color_rgba": parse_color_rgba(raw.get("color"), default=[1.0, 1.0, 1.0, 1.0]),
                "bg_rgba": bg_rgba,
                "border_rgba": border_rgba,
                "border_width": border_width,
                "padding": _finite_float(raw.get("padding"), "padding", default=8.0 if bg_rgba else 0.0, lo=0.0, hi=64.0),
                "border_radius": _finite_float(raw.get("border_radius"), "border_radius", default=8.0, lo=0.0, hi=64.0),
                "max_width": _finite_float(raw.get("max_width"), "max_width", default=0.0, lo=0.0, hi=4096.0),
                "align": align,
                "anchor": anchor,
                "shadow": bool(raw.get("shadow", True)),
            })

        elif kind == "image":
            base.update(_resolve_image_item(raw, path_validator=path_validator))

        elif kind == "rect":
            w = _finite_float(raw.get("width"), "width", lo=1.0, hi=16384.0)
            h = _finite_float(raw.get("height"), "height", lo=1.0, hi=16384.0)
            stroke_rgba = parse_color_rgba(raw.get("color"), default=[0.208, 0.518, 0.894, 1.0])
            label = str(raw.get("label") or "").strip()[:MAX_LABEL_CHARS]
            base.update({
                "x": _finite_float(raw.get("x"), "x"),
                "y": _finite_float(raw.get("y"), "y"),
                "width": w,
                "height": h,
                "color_rgba": stroke_rgba,
                "fill_rgba": parse_color_rgba(raw.get("fill_color")),
                "stroke_width": _finite_float(raw.get("stroke_width"), "stroke_width", default=3.0, lo=0.0, hi=48.0),
                "border_radius": _finite_float(raw.get("border_radius"), "border_radius", default=6.0, lo=0.0, hi=256.0),
                "dashed": bool(raw.get("dashed", False)),
                "label": label,
                "label_color_rgba": parse_color_rgba(raw.get("label_color"), default=[1.0, 1.0, 1.0, 1.0]),
                "label_bg_rgba": parse_color_rgba(raw.get("label_bg_color"), default=stroke_rgba),
            })

        elif kind in ("circle", "ellipse"):
            if "cx" in raw or "cy" in raw or "radius" in raw or "rx" in raw or "ry" in raw:
                cx = _finite_float(raw.get("cx", raw.get("x")), "cx")
                cy = _finite_float(raw.get("cy", raw.get("y")), "cy")
                r_default = raw.get("radius", raw.get("r"))
                rx = _finite_float(raw.get("rx", r_default), "rx", lo=1.0, hi=8192.0)
                ry = _finite_float(raw.get("ry", r_default if r_default is not None else rx), "ry", lo=1.0, hi=8192.0)
            else:
                x = _finite_float(raw.get("x"), "x")
                y = _finite_float(raw.get("y"), "y")
                w = _finite_float(raw.get("width"), "width", lo=2.0, hi=16384.0)
                h = _finite_float(raw.get("height"), "height", lo=2.0, hi=16384.0)
                cx = x + w / 2.0
                cy = y + h / 2.0
                rx = w / 2.0
                ry = h / 2.0
            stroke_rgba = parse_color_rgba(raw.get("color"), default=[0.878, 0.106, 0.141, 1.0])
            label = str(raw.get("label") or "").strip()[:MAX_LABEL_CHARS]
            base.update({
                "cx": cx,
                "cy": cy,
                "rx": rx,
                "ry": ry,
                "color_rgba": stroke_rgba,
                "fill_rgba": parse_color_rgba(raw.get("fill_color")),
                "stroke_width": _finite_float(raw.get("stroke_width"), "stroke_width", default=3.0, lo=0.0, hi=48.0),
                "dashed": bool(raw.get("dashed", False)),
                "label": label,
                "label_color_rgba": parse_color_rgba(raw.get("label_color"), default=[1.0, 1.0, 1.0, 1.0]),
                "label_bg_rgba": parse_color_rgba(raw.get("label_bg_color"), default=stroke_rgba),
            })

        elif kind == "arrow":
            x1 = _finite_float(raw.get("x1", raw.get("from_x", raw.get("x"))), "x1")
            y1 = _finite_float(raw.get("y1", raw.get("from_y", raw.get("y"))), "y1")
            x2 = _finite_float(raw.get("x2", raw.get("to_x")), "x2")
            y2 = _finite_float(raw.get("y2", raw.get("to_y")), "y2")
            stroke_rgba = parse_color_rgba(raw.get("color"), default=[0.878, 0.106, 0.141, 1.0])
            label = str(raw.get("label") or "").strip()[:MAX_LABEL_CHARS]
            base.update({
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "color_rgba": stroke_rgba,
                "stroke_width": _finite_float(raw.get("stroke_width"), "stroke_width", default=3.5, lo=1.0, hi=48.0),
                "head_size": _finite_float(raw.get("head_size"), "head_size", default=14.0, lo=4.0, hi=96.0),
                "dashed": bool(raw.get("dashed", False)),
                "label": label,
                "label_color_rgba": parse_color_rgba(raw.get("label_color"), default=[1.0, 1.0, 1.0, 1.0]),
                "label_bg_rgba": parse_color_rgba(raw.get("label_bg_color"), default=stroke_rgba),
            })

        elif kind == "line":
            raw_pts = raw.get("points")
            points: list[list[float]] = []
            if raw_pts is not None:
                if not isinstance(raw_pts, list) or len(raw_pts) < 2 or len(raw_pts) > MAX_POLYLINE_POINTS:
                    raise MutaError(
                        ERR_INVALID_ARGUMENT,
                        f"line 'points' must have between 2 and {MAX_POLYLINE_POINTS} coordinate pairs",
                    )
                for pt in raw_pts:
                    if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                        raise MutaError(ERR_INVALID_ARGUMENT, "Each point in line 'points' must be [x, y]")
                    points.append([_finite_float(pt[0], "points.x"), _finite_float(pt[1], "points.y")])
            else:
                x1 = _finite_float(raw.get("x1", raw.get("from_x", raw.get("x"))), "x1")
                y1 = _finite_float(raw.get("y1", raw.get("from_y", raw.get("y"))), "y1")
                x2 = _finite_float(raw.get("x2", raw.get("to_x")), "x2")
                y2 = _finite_float(raw.get("y2", raw.get("to_y")), "y2")
                points = [[x1, y1], [x2, y2]]
            base.update({
                "points": points,
                "color_rgba": parse_color_rgba(raw.get("color"), default=[0.965, 0.827, 0.176, 1.0]),
                "stroke_width": _finite_float(raw.get("stroke_width"), "stroke_width", default=3.0, lo=1.0, hi=48.0),
                "dashed": bool(raw.get("dashed", False)),
            })

        normalized.append(base)

    return normalized


def summarize_overlay_item(item: dict[str, Any], *, now_ms: float | None = None) -> dict[str, Any]:
    """Return compact metadata summary for an overlay item (never includes large image/svg blobs)."""
    summary: dict[str, Any] = {
        "id": str(item.get("id") or ""),
        "type": str(item.get("type") or ""),
        "z_index": int(item.get("z_index", 0)),
        "opacity": float(item.get("opacity", 1.0)),
    }
    kind = summary["type"]
    if kind == "text":
        txt = str(item.get("text") or "")
        summary["x"] = item.get("x")
        summary["y"] = item.get("y")
        summary["text_preview"] = txt if len(txt) <= 80 else f"{txt[:79]}…"
    elif kind == "image":
        summary["x"] = item.get("x")
        summary["y"] = item.get("y")
        summary["width"] = item.get("width")
        summary["height"] = item.get("height")
        summary["image_kind"] = item.get("image_kind")
    elif kind == "rect":
        summary["x"] = item.get("x")
        summary["y"] = item.get("y")
        summary["width"] = item.get("width")
        summary["height"] = item.get("height")
        if item.get("label"):
            summary["label"] = item["label"]
    elif kind == "circle":
        summary["cx"] = item.get("cx")
        summary["cy"] = item.get("cy")
        summary["rx"] = item.get("rx")
        summary["ry"] = item.get("ry")
        if item.get("label"):
            summary["label"] = item["label"]
    elif kind == "arrow":
        summary["x1"] = item.get("x1")
        summary["y1"] = item.get("y1")
        summary["x2"] = item.get("x2")
        summary["y2"] = item.get("y2")
        if item.get("label"):
            summary["label"] = item["label"]
    elif kind == "line":
        pts = item.get("points") or []
        summary["point_count"] = len(pts)

    exp = item.get("_expires_at_ms")
    if exp is not None:
        cur = now_ms if now_ms is not None else time.monotonic() * 1000.0
        summary["ttl_remaining_ms"] = max(0, int(round(float(exp) - cur)))
    elif int(item.get("ttl_ms") or 0) > 0:
        summary["ttl_ms"] = int(item["ttl_ms"])
    return summary


class InMemoryOverlayStore:
    """Thread-safe fallback overlay state when Layer 2 Compositor is unavailable (headless tests)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[int, list[dict[str, Any]]] = {}

    def _prune_locked(self, now_ms: float) -> None:
        empty_wids: list[int] = []
        for wid, items in self._windows.items():
            alive = [
                it for it in items
                if it.get("_expires_at_ms") is None or float(it["_expires_at_ms"]) > now_ms
            ]
            if alive:
                self._windows[wid] = alive
            else:
                empty_wids.append(wid)
        for wid in empty_wids:
            self._windows.pop(wid, None)

    def set_items(self, window_id: int, items: list[dict[str, Any]], *, mode: str = "set") -> dict[str, Any]:
        now_ms = time.monotonic() * 1000.0
        stamped: list[dict[str, Any]] = []
        for it in items:
            copy = dict(it)
            ttl = int(copy.get("ttl_ms") or 0)
            copy["_expires_at_ms"] = (now_ms + ttl) if ttl > 0 else None
            stamped.append(copy)

        with self._lock:
            self._prune_locked(now_ms)
            if mode == "add":
                existing = list(self._windows.get(window_id, []))
                by_id = {str(x["id"]): i for i, x in enumerate(existing)}
                for it in stamped:
                    iid = str(it["id"])
                    if iid in by_id:
                        existing[by_id[iid]] = it
                    else:
                        by_id[iid] = len(existing)
                        existing.append(it)
                if len(existing) > MAX_OVERLAY_ITEMS_PER_WINDOW:
                    existing = existing[-MAX_OVERLAY_ITEMS_PER_WINDOW:]
                final_items = existing
            else:
                final_items = stamped

            if final_items:
                self._windows[window_id] = final_items
            else:
                self._windows.pop(window_id, None)

            return {
                "ok": True,
                "window_id": window_id,
                "mode": mode,
                "item_count": len(final_items),
                "items": [summarize_overlay_item(it, now_ms=now_ms) for it in final_items],
                "backend": "fallback_memory",
            }

    def clear(self, window_id: int, item_ids: list[str] | None = None) -> dict[str, Any]:
        now_ms = time.monotonic() * 1000.0
        ids_set = {str(x) for x in (item_ids or []) if str(x)}
        with self._lock:
            self._prune_locked(now_ms)
            if window_id == 0:
                cleared_windows = len(self._windows)
                cleared_items = sum(len(v) for v in self._windows.values())
                self._windows.clear()
                return {
                    "ok": True,
                    "window_id": 0,
                    "cleared_windows": cleared_windows,
                    "cleared_items": cleared_items,
                    "remaining_count": 0,
                    "backend": "fallback_memory",
                }

            existing = self._windows.get(window_id, [])
            if not ids_set:
                removed = len(existing)
                self._windows.pop(window_id, None)
                return {
                    "ok": True,
                    "window_id": window_id,
                    "cleared_items": removed,
                    "remaining_count": 0,
                    "backend": "fallback_memory",
                }

            kept = [it for it in existing if str(it.get("id")) not in ids_set]
            removed = len(existing) - len(kept)
            if kept:
                self._windows[window_id] = kept
            else:
                self._windows.pop(window_id, None)
            return {
                "ok": True,
                "window_id": window_id,
                "cleared_items": removed,
                "remaining_count": len(kept),
                "items": [summarize_overlay_item(it, now_ms=now_ms) for it in kept],
                "backend": "fallback_memory",
            }

    def list_overlays(self, window_id: int = 0) -> dict[str, Any]:
        now_ms = time.monotonic() * 1000.0
        with self._lock:
            self._prune_locked(now_ms)
            if window_id > 0:
                items = self._windows.get(window_id, [])
                return {
                    "window_id": window_id,
                    "item_count": len(items),
                    "items": [summarize_overlay_item(it, now_ms=now_ms) for it in items],
                    "backend": "fallback_memory",
                }
            return {
                "windows": [
                    {
                        "window_id": wid,
                        "item_count": len(items),
                        "items": [summarize_overlay_item(it, now_ms=now_ms) for it in items],
                    }
                    for wid, items in sorted(self._windows.items())
                ],
                "backend": "fallback_memory",
            }
