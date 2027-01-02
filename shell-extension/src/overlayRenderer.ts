import Cairo from 'cairo';
import Pango from 'gi://Pango';
import PangoCairo from 'gi://PangoCairo';
import Rsvg from 'gi://Rsvg';

import type {
  OverlayArrowItem,
  OverlayCircleItem,
  OverlayImageItem,
  OverlayItem,
  OverlayLineItem,
  OverlayRectItem,
  OverlayTextItem,
  RgbaTuple,
} from './types.js';

export interface PreparedOverlayItem {
  spec: OverlayItem;
  expiresAtMs: number;
  rsvgHandle?: any | null;
}

const _encoder = new TextEncoder();
const _SAFE_B64_RE = /^[A-Za-z0-9+/=\s]+$/;
const _UNSAFE_SVG_RE =
  /<!(?:DOCTYPE|ENTITY)\b|<\s*(?:script|foreignObject|iframe|object|embed|audio|video)\b|\b(?:href|xlink:href|src)\s*=\s*['"]\s*(?:https?:|file:|ftp:|javascript:|vbscript:|data:(?!image\/png;base64,)|\/\/)|url\(\s*['"]?\s*(?:https?:|file:|ftp:|javascript:|data:|\/\/)|@import\b|\bon[a-z]+\s*=/i;

function isSafeInlineSvg(svg: string): boolean {
  if (!svg || svg.length > 256 * 1024 || _UNSAFE_SVG_RE.test(svg)) {
    return false;
  }
  // SEC-23: Reject any child tags/comments inside <style>...</style> and re-check combined CSS text
  const styleRe = /<\s*style\b[^>]*>([\s\S]*?)<\s*\/\s*style\s*>/gi;
  let styleMatch: RegExpExecArray | null;
  while ((styleMatch = styleRe.exec(svg)) !== null) {
    const body = styleMatch[1] || '';
    if (body.includes('<') || /@import\b|url\(\s*['"]?\s*(?!#)/i.test(body)) {
      return false;
    }
  }

  // SEC-23: Cap <use> count, enforce local #id references only, and reject cycles / deep chains / fanout bombs
  let useCount = 0;
  const edges = new Map<string, string[]>();

  // Map element id -> direct <use href="#target"> references inside that element's subtree or self
  // For flat/nested defs, also track any <use id="A" href="#B"> and container <g id="A">...<use href="#B">...
  const containerStack: string[] = [];
  const tokenRe = /<\s*(\/?)\s*([A-Za-z_][\w:.-]*)([^>]*?)(\/?)\s*>/g;
  let tok: RegExpExecArray | null;
  while ((tok = tokenRe.exec(svg)) !== null) {
    const isClose = tok[1] === '/';
    const tagName = (tok[2] || '').toLowerCase().split(':').pop() || '';
    const attrs = tok[3] || '';
    const selfClose = tok[4] === '/';

    if (isClose) {
      if (containerStack.length > 0) {
        containerStack.pop();
      }
      continue;
    }

    const idMatch = /\bid\s*=\s*['"]([^'"]+)['"]/i.exec(attrs);
    const elemId = idMatch ? idMatch[1].trim() : '';

    if (tagName === 'use') {
      useCount += 1;
      if (useCount > 32) {
        return false;
      }
      const hrefMatch = /\b(?:xlink:)?href\s*=\s*['"]([^'"]*)['"]/i.exec(attrs);
      if (hrefMatch) {
        const href = hrefMatch[1].trim();
        if (!href.startsWith('#') || href.length <= 1) {
          return false;
        }
        const targetId = href.slice(1);
        if (elemId) {
          if (elemId === targetId) return false;
          const arr = edges.get(elemId) || [];
          arr.push(targetId);
          edges.set(elemId, arr);
        }
        for (const ancestorId of containerStack) {
          if (ancestorId) {
            if (ancestorId === targetId) return false;
            const arr = edges.get(ancestorId) || [];
            arr.push(targetId);
            edges.set(ancestorId, arr);
          }
        }
      }
    }

    if (!selfClose) {
      containerStack.push(elemId);
    }
  }

  const memoCount = new Map<string, number>();
  const visiting = new Set<string>();
  const countExpansions = (nodeId: string, depth: number): number => {
    if (depth > 4 || visiting.has(nodeId)) {
      return -1;
    }
    const cached = memoCount.get(nodeId);
    if (cached !== undefined) {
      return cached;
    }
    visiting.add(nodeId);
    let total = 1;
    for (const nextId of edges.get(nodeId) || []) {
      const sub = countExpansions(nextId, depth + 1);
      if (sub < 0) return -1;
      total += sub;
      if (total > 64) return -1;
    }
    visiting.delete(nodeId);
    memoCount.set(nodeId, total);
    return total;
  };

  for (const id of edges.keys()) {
    if (countExpansions(id, 0) < 0) {
      return false;
    }
  }
  return true;
}

function setRgba(cr: any, rgba: RgbaTuple): void {
  cr.setSourceRGBA(rgba[0], rgba[1], rgba[2], rgba[3]);
}

function traceRoundedRect(cr: any, x: number, y: number, w: number, h: number, r: number): void {
  const rad = Math.max(0, Math.min(r, w / 2, h / 2));
  cr.newSubPath();
  if (rad <= 0.01) {
    cr.rectangle(x, y, w, h);
    return;
  }
  const pi = Math.PI;
  cr.arc(x + w - rad, y + rad, rad, -pi / 2, 0);
  cr.arc(x + w - rad, y + h - rad, rad, 0, pi / 2);
  cr.arc(x + rad, y + h - rad, rad, pi / 2, pi);
  cr.arc(x + rad, y + rad, rad, pi, (3 * pi) / 2);
  cr.closePath();
}

function makeFontDesc(sizePx: number, bold: boolean, italic: boolean, monospace: boolean): any {
  const family = monospace ? 'Monospace' : 'Sans';
  const desc = Pango.FontDescription.from_string(`${family} 12`);
  desc.set_absolute_size(Math.max(8, sizePx) * Pango.SCALE);
  if (bold) desc.set_weight(Pango.Weight.BOLD);
  if (italic) desc.set_style(Pango.Style.ITALIC);
  return desc;
}

function compileImageHandle(item: OverlayImageItem): any | null {
  try {
    if (item.image_kind === 'svg') {
      const svg = (item.svg || '').trim();
      if (!isSafeInlineSvg(svg)) {
        return null;
      }
      return Rsvg.Handle.new_from_data(_encoder.encode(svg));
    }

    const rawB64 = (item.png_base64 || '').trim();
    if (!rawB64 || !_SAFE_B64_RE.test(rawB64)) {
      return null;
    }
    const cleanB64 = rawB64.replace(/\s+/g, '');
    const natW = Math.max(1, Math.round(item.natural_width || item.width || 1));
    const natH = Math.max(1, Math.round(item.natural_height || item.height || 1));
    const wrapper =
      `<svg xmlns="http://www.w3.org/2000/svg" width="${natW}" height="${natH}" viewBox="0 0 ${natW} ${natH}">` +
      `<image width="${natW}" height="${natH}" preserveAspectRatio="none" href="data:image/png;base64,${cleanB64}"/>` +
      `</svg>`;
    return Rsvg.Handle.new_from_data(_encoder.encode(wrapper));
  } catch (err) {
    try {
      logError(err, 'Muta: Failed to compile overlay image handle');
    } catch {
      // Ignore in standalone test harness
    }
    return null;
  }
}

export function prepareOverlayItem(spec: OverlayItem, nowMs = Date.now()): PreparedOverlayItem {
  const ttl = Number(spec.ttl_ms || 0);
  const expiresAtMs = ttl > 0 ? nowMs + ttl : 0;
  let rsvgHandle: any | null = null;
  if (spec.type === 'image') {
    rsvgHandle = compileImageHandle(spec);
  }
  return { spec, expiresAtMs, rsvgHandle };
}

function drawLabelPill(
  cr: any,
  rawX: number,
  rawY: number,
  label: string,
  fgRgba: RgbaTuple,
  bgRgba: RgbaTuple | null,
  logicalW: number,
  logicalH: number
): void {
  const text = (label || '').trim();
  if (!text) return;

  const layout = PangoCairo.create_layout(cr);
  layout.set_font_description(makeFontDesc(12, true, false, false));
  layout.set_wrap(Pango.WrapMode.WORD_CHAR);
  const maxTextW = Math.max(60, Math.min(320, logicalW - 24));
  layout.set_width(Math.floor(maxTextW * Pango.SCALE));
  layout.set_text(text, -1);

  const [tw, th] = layout.get_pixel_size();
  const padX = 7;
  const padY = 3;
  const boxW = tw + padX * 2;
  const boxH = th + padY * 2;

  const bx = Math.max(2, Math.min(rawX, Math.max(2, logicalW - boxW - 2)));
  const by = Math.max(2, Math.min(rawY, Math.max(2, logicalH - boxH - 2)));

  cr.save();
  // Soft drop shadow
  traceRoundedRect(cr, bx, by + 1.5, boxW, boxH, 5);
  cr.setSourceRGBA(0, 0, 0, 0.28);
  cr.fill();

  const pillBg: RgbaTuple = bgRgba ?? [0.08, 0.1, 0.14, 0.9];
  traceRoundedRect(cr, bx, by, boxW, boxH, 5);
  setRgba(cr, pillBg);
  cr.fill();

  setRgba(cr, fgRgba);
  cr.moveTo(bx + padX, by + padY);
  PangoCairo.show_layout(cr, layout);
  cr.restore();
}

function drawTextItem(cr: any, item: OverlayTextItem, logicalW: number, logicalH: number): void {
  const layout = PangoCairo.create_layout(cr);
  layout.set_font_description(
    makeFontDesc(item.font_size || 15, item.bold, item.italic, item.monospace)
  );
  layout.set_wrap(Pango.WrapMode.WORD_CHAR);
  if (item.align === 'center') {
    layout.set_alignment(Pango.Alignment.CENTER);
  } else if (item.align === 'right') {
    layout.set_alignment(Pango.Alignment.RIGHT);
  } else {
    layout.set_alignment(Pango.Alignment.LEFT);
  }

  const pad = Math.max(0, Number(item.padding ?? 0));
  const autoMaxW = Math.max(80, logicalW - pad * 2 - 16);
  const wrapW = item.max_width > 0 ? Math.min(item.max_width, autoMaxW) : autoMaxW;
  layout.set_width(Math.floor(wrapW * Pango.SCALE));
  layout.set_text(item.text, -1);

  const [tw, th] = layout.get_pixel_size();
  const boxW = Math.max(1, tw + pad * 2);
  const boxH = Math.max(1, th + pad * 2);

  let bx = item.x;
  let by = item.y;
  if (item.anchor === 'top_right') {
    bx -= boxW;
  } else if (item.anchor === 'bottom_left') {
    by -= boxH;
  } else if (item.anchor === 'bottom_right') {
    bx -= boxW;
    by -= boxH;
  } else if (item.anchor === 'center') {
    bx -= boxW / 2;
    by -= boxH / 2;
  }

  // Keep card cleanly visible inside window if slightly overflowing right/bottom edge
  if (bx + boxW > logicalW - 2) {
    bx = Math.max(2, logicalW - boxW - 2);
  }
  if (by + boxH > logicalH - 2) {
    by = Math.max(2, logicalH - boxH - 2);
  }

  const rad = Math.max(0, Number(item.border_radius ?? 0));

  if (item.bg_rgba) {
    if (item.shadow) {
      cr.save();
      traceRoundedRect(cr, bx, by + 3, boxW, boxH, rad);
      cr.setSourceRGBA(0, 0, 0, 0.34);
      cr.fill();
      cr.restore();
    }
    cr.save();
    traceRoundedRect(cr, bx, by, boxW, boxH, rad);
    setRgba(cr, item.bg_rgba);
    cr.fill();
    cr.restore();
  }

  if (item.border_rgba && item.border_width > 0) {
    cr.save();
    traceRoundedRect(cr, bx, by, boxW, boxH, rad);
    setRgba(cr, item.border_rgba);
    cr.setLineWidth(item.border_width);
    cr.stroke();
    cr.restore();
  }

  // For centered/right alignment, align within the measured text box width
  layout.set_width(Math.floor(Math.max(1, tw) * Pango.SCALE));

  const tx = bx + pad;
  const ty = by + pad;

  if (!item.bg_rgba && item.shadow) {
    cr.save();
    cr.setSourceRGBA(0, 0, 0, 0.65);
    cr.moveTo(tx + 1, ty + 1.5);
    PangoCairo.show_layout(cr, layout);
    cr.restore();
  }

  cr.save();
  setRgba(cr, item.color_rgba);
  cr.moveTo(tx, ty);
  PangoCairo.show_layout(cr, layout);
  cr.restore();
}

function drawImageItem(cr: any, prepared: PreparedOverlayItem): void {
  const item = prepared.spec as OverlayImageItem;
  const handle = prepared.rsvgHandle;
  if (!handle || item.width <= 0 || item.height <= 0) return;

  const { x, y, width, height } = item;
  const rad = Math.max(0, Number(item.border_radius ?? 0));

  if (item.bg_rgba) {
    cr.save();
    traceRoundedRect(cr, x, y, width, height, rad);
    setRgba(cr, item.bg_rgba);
    cr.fill();
    cr.restore();
  }

  const natW = Math.max(1, item.natural_width || width);
  const natH = Math.max(1, item.natural_height || height);
  let dx = x;
  let dy = y;
  let dw = width;
  let dh = height;

  if (item.fit === 'contain') {
    const scale = Math.min(width / natW, height / natH);
    dw = natW * scale;
    dh = natH * scale;
    dx = x + (width - dw) / 2;
    dy = y + (height - dh) / 2;
  } else if (item.fit === 'cover') {
    const scale = Math.max(width / natW, height / natH);
    dw = natW * scale;
    dh = natH * scale;
    dx = x + (width - dw) / 2;
    dy = y + (height - dh) / 2;
  }

  cr.save();
  traceRoundedRect(cr, x, y, width, height, rad);
  cr.clip();
  try {
    const vp = new Rsvg.Rectangle({ x: dx, y: dy, width: dw, height: dh });
    handle.render_document(cr, vp);
  } catch {
    // Ignore render error for malformed SVG
  }
  cr.restore();

  if (item.border_rgba && item.border_width > 0) {
    cr.save();
    traceRoundedRect(cr, x, y, width, height, rad);
    setRgba(cr, item.border_rgba);
    cr.setLineWidth(item.border_width);
    cr.stroke();
    cr.restore();
  }
}

function drawRectItem(cr: any, item: OverlayRectItem, logicalW: number, logicalH: number): void {
  const { x, y, width, height } = item;
  const rad = Math.max(0, Number(item.border_radius ?? 0));

  if (item.fill_rgba) {
    cr.save();
    traceRoundedRect(cr, x, y, width, height, rad);
    setRgba(cr, item.fill_rgba);
    cr.fill();
    cr.restore();
  }

  if (item.stroke_width > 0 && item.color_rgba) {
    cr.save();
    traceRoundedRect(cr, x, y, width, height, rad);
    setRgba(cr, item.color_rgba);
    cr.setLineWidth(item.stroke_width);
    if (item.dashed) {
      cr.setDash([8, 5], 0);
    }
    cr.stroke();
    cr.restore();
  }

  if (item.label) {
    const labelY = y >= 26 ? y - 24 : y + 4;
    drawLabelPill(
      cr,
      x,
      labelY,
      item.label,
      item.label_color_rgba,
      item.label_bg_rgba,
      logicalW,
      logicalH
    );
  }
}

function drawCircleItem(cr: any, item: OverlayCircleItem, logicalW: number, logicalH: number): void {
  const { cx, cy, rx, ry } = item;
  if (rx <= 0 || ry <= 0) return;

  const traceEllipse = () => {
    cr.save();
    cr.translate(cx, cy);
    cr.scale(rx, ry);
    cr.newSubPath();
    cr.arc(0, 0, 1, 0, Math.PI * 2);
    cr.restore();
  };

  if (item.fill_rgba) {
    cr.save();
    traceEllipse();
    setRgba(cr, item.fill_rgba);
    cr.fill();
    cr.restore();
  }

  if (item.stroke_width > 0 && item.color_rgba) {
    cr.save();
    traceEllipse();
    setRgba(cr, item.color_rgba);
    cr.setLineWidth(item.stroke_width);
    if (item.dashed) {
      cr.setDash([8, 5], 0);
    }
    cr.stroke();
    cr.restore();
  }

  if (item.label) {
    const labelY = cy - ry >= 26 ? cy - ry - 24 : cy - ry + 4;
    drawLabelPill(
      cr,
      cx - rx,
      labelY,
      item.label,
      item.label_color_rgba,
      item.label_bg_rgba,
      logicalW,
      logicalH
    );
  }
}

function drawArrowItem(cr: any, item: OverlayArrowItem, logicalW: number, logicalH: number): void {
  const { x1, y1, x2, y2 } = item;
  const dx = x2 - x1;
  const dy = y2 - y1;
  const len = Math.hypot(dx, dy);
  if (len < 0.5) return;

  const angle = Math.atan2(dy, dx);
  const headLen = Math.min(Math.max(6, item.head_size || 14), Math.max(8, len * 0.75));
  const headAngle = Math.PI / 6.5;
  const shaftTrim = headLen * 0.68;

  const sx2 = x2 - Math.cos(angle) * shaftTrim;
  const sy2 = y2 - Math.sin(angle) * shaftTrim;

  // Shaft
  cr.save();
  setRgba(cr, item.color_rgba);
  cr.setLineWidth(item.stroke_width || 3.5);
  cr.setLineCap(Cairo.LineCap.ROUND);
  if (item.dashed) {
    cr.setDash([8, 5], 0);
  }
  cr.moveTo(x1, y1);
  cr.lineTo(sx2, sy2);
  cr.stroke();
  cr.restore();

  // Crisp filled arrowhead with subtle dart notch
  const leftX = x2 - headLen * Math.cos(angle - headAngle);
  const leftY = y2 - headLen * Math.sin(angle - headAngle);
  const rightX = x2 - headLen * Math.cos(angle + headAngle);
  const rightY = y2 - headLen * Math.sin(angle + headAngle);
  const notchX = x2 - headLen * 0.74 * Math.cos(angle);
  const notchY = y2 - headLen * 0.74 * Math.sin(angle);

  cr.save();
  setRgba(cr, item.color_rgba);
  cr.moveTo(x2, y2);
  cr.lineTo(leftX, leftY);
  cr.lineTo(notchX, notchY);
  cr.lineTo(rightX, rightY);
  cr.closePath();
  cr.fill();
  cr.restore();

  if (item.label) {
    drawLabelPill(
      cr,
      x1 - 4,
      y1 - 24,
      item.label,
      item.label_color_rgba,
      item.label_bg_rgba,
      logicalW,
      logicalH
    );
  }
}

function drawLineItem(cr: any, item: OverlayLineItem): void {
  const pts = item.points;
  if (!pts || pts.length < 2) return;

  cr.save();
  setRgba(cr, item.color_rgba);
  cr.setLineWidth(item.stroke_width || 3);
  cr.setLineCap(Cairo.LineCap.ROUND);
  cr.setLineJoin(Cairo.LineJoin.ROUND);
  if (item.dashed) {
    cr.setDash([8, 5], 0);
  }
  cr.moveTo(pts[0][0], pts[0][1]);
  for (let i = 1; i < pts.length; i++) {
    cr.lineTo(pts[i][0], pts[i][1]);
  }
  cr.stroke();
  cr.restore();
}

/**
 * Draw all prepared overlay items onto a Cairo context scaled to logical window pixels.
 */
export function drawOverlayItems(
  cr: any,
  logicalW: number,
  logicalH: number,
  items: PreparedOverlayItem[]
): void {
  if (logicalW <= 0 || logicalH <= 0 || items.length === 0) return;

  cr.save();
  cr.rectangle(0, 0, logicalW, logicalH);
  cr.clip();

  // Stable z-index ordering
  const ordered = items
    .map((item, idx) => ({ item, idx }))
    .sort((a, b) => (a.item.spec.z_index - b.item.spec.z_index) || (a.idx - b.idx));

  for (const { item } of ordered) {
    const opacity = Math.max(0, Math.min(1, Number(item.spec.opacity ?? 1)));
    if (opacity <= 0.001) continue;

    const useGroup = opacity < 0.999;
    if (useGroup) {
      cr.pushGroup();
    }

    switch (item.spec.type) {
      case 'text':
        drawTextItem(cr, item.spec, logicalW, logicalH);
        break;
      case 'image':
        drawImageItem(cr, item);
        break;
      case 'rect':
        drawRectItem(cr, item.spec, logicalW, logicalH);
        break;
      case 'circle':
        drawCircleItem(cr, item.spec, logicalW, logicalH);
        break;
      case 'arrow':
        drawArrowItem(cr, item.spec, logicalW, logicalH);
        break;
      case 'line':
        drawLineItem(cr, item.spec);
        break;
    }

    if (useGroup) {
      cr.popGroupToSource();
      cr.paintWithAlpha(opacity);
    }
  }

  cr.restore();
}

export function summarizePreparedItem(prepared: PreparedOverlayItem, nowMs = Date.now()): Record<string, any> {
  const s = prepared.spec;
  const out: Record<string, any> = {
    id: s.id,
    type: s.type,
    z_index: s.z_index,
    opacity: s.opacity,
  };
  if (s.type === 'text') {
    out.x = s.x;
    out.y = s.y;
    out.text_preview = s.text.length <= 80 ? s.text : `${s.text.slice(0, 79)}…`;
  } else if (s.type === 'image') {
    out.x = s.x;
    out.y = s.y;
    out.width = s.width;
    out.height = s.height;
    out.image_kind = s.image_kind;
  } else if (s.type === 'rect') {
    out.x = s.x;
    out.y = s.y;
    out.width = s.width;
    out.height = s.height;
    if (s.label) out.label = s.label;
  } else if (s.type === 'circle') {
    out.cx = s.cx;
    out.cy = s.cy;
    out.rx = s.rx;
    out.ry = s.ry;
    if (s.label) out.label = s.label;
  } else if (s.type === 'arrow') {
    out.x1 = s.x1;
    out.y1 = s.y1;
    out.x2 = s.x2;
    out.y2 = s.y2;
    if (s.label) out.label = s.label;
  } else if (s.type === 'line') {
    out.point_count = s.points.length;
  }
  if (prepared.expiresAtMs > 0) {
    out.ttl_remaining_ms = Math.max(0, Math.round(prepared.expiresAtMs - nowMs));
  }
  return out;
}
