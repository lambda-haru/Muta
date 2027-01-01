import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import PangoCairo from 'gi://PangoCairo';
import Rsvg from 'gi://Rsvg';
import St from 'gi://St';

import {
  ensureHighlighterLoaded,
  highlightCodeToPangoSync,
  isHighlighterReady,
} from './codeHighlight.js';
import {
  parseInlineMarkdown,
  parseMarkdownBlocks,
  type AlertKind,
  type InlineComplexMath,
  type MdBlock,
  type ParsedInline,
} from './markdownParser.js';
import {
  ensureMathJaxLoaded,
  getMathRsvgHandle,
  isMathJaxFailed,
  isMathJaxReady,
  measureMathPixels,
  renderMathSvgSync,
} from './mathRenderer.js';
import { DEFAULT_DARK_THEME, type SidebarThemePalette } from './theme.js';

export interface MarkdownRenderOptions {
  /** Base UI logical font size in px (10..20, default 12). */
  fontSize?: number;
  /** Available card content width in logical px (helps table & wrap sizing). */
  contentWidth?: number;
  /** Active GTK/Libadwaita theme palette for inline Pango, code highlight, and MathJax SVGs. */
  theme?: SidebarThemePalette;
  /** Localized short labels for widget controls. */
  labels?: {
    copy?: string;
    copied?: string;
    wrap?: string;
  };
}

interface ResolvedShape {
  handle: any;
  widthPx: number;
  heightPx: number;
  ascentPx: number;
}

const _utf8Encoder = new TextEncoder();

function getStageScaleFactor(): number {
  try {
    return St.ThemeContext.get_for_stage(global.stage)?.scale_factor || 1;
  } catch {
    return 1;
  }
}

function getBaseFontDesc(pixelSize: number, bold = false, italic = false): any {
  let desc: any;
  try {
    desc = St.ThemeContext.get_for_stage(global.stage)?.get_font?.()?.copy?.();
  } catch {
    desc = null;
  }
  if (!desc) {
    desc = Pango.FontDescription.from_string('Sans 12');
  }
  desc.set_absolute_size(Math.max(8, pixelSize) * Pango.SCALE);
  if (bold) desc.set_weight(Pango.Weight.BOLD);
  if (italic) desc.set_style(Pango.Style.ITALIC);
  return desc;
}

function parseHexRgba(hex: string): [number, number, number, number] {
  const clean = hex.replace('#', '');
  if (clean.length === 6) {
    const r = parseInt(clean.slice(0, 2), 16) / 255;
    const g = parseInt(clean.slice(2, 4), 16) / 255;
    const b = parseInt(clean.slice(4, 6), 16) / 255;
    return [r, g, b, 1];
  }
  return [0.89, 0.91, 0.94, 1];
}

function configureWrappedLabel(label: any, wrap = true): void {
  label.clutter_text.line_wrap = wrap;
  label.clutter_text.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
  label.clutter_text.ellipsize = 0; // Pango.EllipsizeMode.NONE
}

/**
 * Custom St.DrawingArea widget that renders wrapped Pango markup with inline
 * MathJax SVG formulas aligned directly on the text baseline via
 * `Pango.attr_shape_new` + `PangoCairo.context_set_shape_renderer` + `Rsvg`.
 */
const InlineRichTextArea = GObject.registerClass(
  class InlineRichTextArea extends St.DrawingArea {
    // Use `declare` so ES2022 class field initializers never overwrite values set inside `_init()`
    declare private _pangoMarkup: string;
    declare private _shapes: ResolvedShape[];
    declare private _fontSizePx: number;
    declare private _fgRgba: [number, number, number, number];
    declare private _bold: boolean;
    declare private _italic: boolean;
    declare private _measureSurface: any;
    declare private _measureCr: any;

    _init(params: {
      pangoMarkup: string;
      shapes: ResolvedShape[];
      fontSizePx: number;
      colorHex: string;
      bold?: boolean;
      italic?: boolean;
      styleClass?: string;
    }) {
      super._init({
        style_class: params.styleClass || 'muta-md-inline-math-area',
        x_expand: true,
      });
      this._pangoMarkup = params.pangoMarkup;
      this._shapes = params.shapes;
      this._fontSizePx = params.fontSizePx;
      this._fgRgba = parseHexRgba(params.colorHex);
      this._bold = Boolean(params.bold);
      this._italic = Boolean(params.italic);
      this._measureSurface = null;
      this._measureCr = null;
    }

    private _buildLayout(cr: any, widthPx: number): { layout: any; shapeByByte: Map<number, ResolvedShape> } {
      const scale = getStageScaleFactor();
      const effFontPx = this._fontSizePx * scale;
      const layout = PangoCairo.create_layout(cr);
      layout.set_font_description(getBaseFontDesc(effFontPx, this._bold, this._italic));
      layout.set_wrap(Pango.WrapMode.WORD_CHAR);
      if (widthPx > 0) {
        layout.set_width(Math.floor(widthPx * Pango.SCALE));
      } else {
        layout.set_width(-1);
      }

      let attrList: any;
      let plainText: string;
      try {
        const parsed = Pango.parse_markup(this._pangoMarkup, -1, '\0');
        attrList = parsed[1];
        plainText = parsed[2];
      } catch {
        attrList = new Pango.AttrList();
        plainText = this._pangoMarkup.replace(/<[^>]+>/g, '');
      }

      layout.set_text(plainText, -1);

      const bytes = _utf8Encoder.encode(plainText);
      const shapeByByte = new Map<number, ResolvedShape>();
      const padX = Math.max(1, Math.round(2 * scale));
      const padY = Math.max(1, Math.round(1 * scale));
      let shapeIdx = 0;

      for (let i = 0; i < bytes.length - 2; i++) {
        // U+FFFC in UTF-8 is 0xEF 0xBF 0xBC
        if (bytes[i] === 0xef && bytes[i + 1] === 0xbf && bytes[i + 2] === 0xbc) {
          const shape = this._shapes[shapeIdx++];
          if (shape) {
            const w = shape.widthPx + padX * 2;
            const h = shape.heightPx + padY * 2;
            const rect = new Pango.Rectangle({
              x: 0,
              y: -(shape.ascentPx + padY) * Pango.SCALE,
              width: w * Pango.SCALE,
              height: h * Pango.SCALE,
            });
            const attr = Pango.attr_shape_new(rect, rect);
            attr.start_index = i;
            attr.end_index = i + 3;
            attrList.insert(attr);
            shapeByByte.set(i, shape);
          }
          i += 2;
        }
      }

      layout.set_attributes(attrList);
      return { layout, shapeByByte };
    }

    private _ensureMeasureContext(): any {
      if (!this._measureCr) {
        this._measureSurface = new Cairo.ImageSurface(Cairo.Format.ARGB32, 1, 1);
        this._measureCr = new Cairo.Context(this._measureSurface);
      }
      return this._measureCr;
    }

    vfunc_get_preferred_width(_forHeight: number): [number, number] {
      if (!this._pangoMarkup) return [0, 1];
      const cr = this._ensureMeasureContext();
      const { layout } = this._buildLayout(cr, -1);
      const [natW] = layout.get_pixel_size();
      return [0, Math.max(1, Math.ceil(natW))];
    }

    vfunc_get_preferred_height(forWidth: number): [number, number] {
      if (!this._pangoMarkup) return [1, 1];
      const cr = this._ensureMeasureContext();
      const { layout } = this._buildLayout(cr, forWidth > 0 ? forWidth : -1);
      const [, natH] = layout.get_pixel_size();
      const h = Math.max(1, Math.ceil(natH) + 2);
      return [h, h];
    }

    vfunc_repaint(): void {
      if (!this._pangoMarkup) return;
      const cr = this.get_context();
      try {
        const [surfW] = this.get_surface_size();
        if (surfW <= 0) return;

        const scale = getStageScaleFactor();
        const padX = Math.max(1, Math.round(2 * scale));
        const { layout, shapeByByte } = this._buildLayout(cr, surfW);

        PangoCairo.context_set_shape_renderer(
          layout.get_context(),
          (cr2: any, attr: any, _doPath: boolean) => {
            const startByte = attr?.attr?.start_index;
            const shape = typeof startByte === 'number' ? shapeByByte.get(startByte) : undefined;
            if (!shape?.handle) return;
            const [cx, cy] = cr2.getCurrentPoint();
            cr2.save();
            try {
              const vp = new Rsvg.Rectangle({
                x: cx + padX,
                y: cy - shape.ascentPx,
                width: shape.widthPx,
                height: shape.heightPx,
              });
              shape.handle.render_document(cr2, vp);
            } catch {
              // Ignore malformed SVG draw failure
            } finally {
              cr2.restore();
            }
          }
        );

        cr.setSourceRGBA(this._fgRgba[0], this._fgRgba[1], this._fgRgba[2], this._fgRgba[3]);
        cr.moveTo(0, 1);
        PangoCairo.show_layout(cr, layout);
      } finally {
        cr.$dispose?.();
      }
    }

    vfunc_destroy(): void {
      if (this._measureCr) {
        this._measureCr.$dispose?.();
        this._measureCr = null;
      }
      this._measureSurface = null;
      super.vfunc_destroy();
    }
  }
);

function buildFallbackMarkup(parsed: ParsedInline): string {
  if (parsed.complexMaths.length === 0) return parsed.pangoMarkup;
  let idx = 0;
  return parsed.pangoMarkup.replace(/\uFFFC/g, () => {
    const item = parsed.complexMaths[idx++];
    return item ? item.fallbackPango : '';
  });
}

function makeSimpleMarkupLabel(
  pangoMarkup: string,
  rawFallback: string,
  styleClass: string,
  wrap = true
): any {
  const label = new St.Label({ style_class: styleClass, x_expand: true });
  configureWrappedLabel(label, wrap);
  try {
    label.clutter_text.set_markup(pangoMarkup);
  } catch {
    label.set_text(rawFallback);
  }
  return label;
}

interface TextStyleSpec {
  styleClass: string;
  colorHex: string;
  fontScale: number;
  bold?: boolean;
  italic?: boolean;
}

function resolveStyleSpec(styleClass: string, theme: SidebarThemePalette): TextStyleSpec {
  switch (styleClass) {
    case 'muta-md-h1':
      return { styleClass, colorHex: theme.fgHeadingHex, fontScale: 1.18, bold: true };
    case 'muta-md-h2':
      return { styleClass, colorHex: theme.fgHeadingHex, fontScale: 1.08, bold: true };
    case 'muta-md-h3':
      return { styleClass, colorHex: theme.fgHeadingHex, fontScale: 1.0, bold: true };
    case 'muta-md-h4':
      return { styleClass, colorHex: theme.fgSecondaryHex, fontScale: 0.96, bold: true };
    case 'muta-md-h5':
    case 'muta-md-h6':
      return { styleClass, colorHex: theme.fgMutedHex, fontScale: 0.92, bold: true };
    case 'muta-md-quote-text':
      return { styleClass, colorHex: theme.fgSecondaryHex, fontScale: 0.92, italic: true };
    case 'muta-md-table-cell':
      return { styleClass, colorHex: theme.fgHex, fontScale: 0.92 };
    case 'muta-md-table-head-text':
      return { styleClass, colorHex: theme.fgHeadingHex, fontScale: 0.92, bold: true };
    case 'muta-md-task-done':
      return { styleClass, colorHex: theme.fgMutedHex, fontScale: 1.0 };
    default:
      return { styleClass, colorHex: theme.fgHex, fontScale: 1.0 };
  }
}

/**
 * Build a rich inline text widget.
 * - If no complex math is present: lightweight `St.Label` with Pango markup.
 * - If complex inline math is present: `InlineRichTextArea` (PangoCairo + Rsvg),
 *   lazy-loading MathJax once and upgrading in-place when ready.
 */
function makeRichTextWidget(raw: string, styleClass: string, opts: Required<MarkdownRenderOptions>): any {
  const parsed = parseInlineMarkdown(raw, opts.theme);
  if (parsed.complexMaths.length === 0) {
    return makeSimpleMarkupLabel(parsed.pangoMarkup, raw, styleClass);
  }

  const spec = resolveStyleSpec(styleClass, opts.theme);
  const effLogicalFont = opts.fontSize * spec.fontScale;

  const buildInlineContent = (): any => {
    const scale = getStageScaleFactor();
    const shapes: ResolvedShape[] = [];
    let markupOut = '';
    let lastPos = 0;
    let mathIdx = 0;
    let hasAnySvg = false;

    // Replace each \uFFFC: keep as \uFFFC when SVG succeeds, or substitute fallback markup on error
    const src = parsed.pangoMarkup;
    for (let i = 0; i < src.length; i++) {
      if (src[i] === '\uFFFC') {
        markupOut += src.slice(lastPos, i);
        const item: InlineComplexMath | undefined = parsed.complexMaths[mathIdx++];
        const rendered = item ? renderMathSvgSync(item.tex, false) : null;
        if (rendered && rendered.ok) {
          const handle = getMathRsvgHandle(rendered, spec.colorHex);
          if (handle) {
            const dims = measureMathPixels(rendered, effLogicalFont * scale, false);
            shapes.push({
              handle,
              widthPx: dims.widthPx,
              heightPx: dims.heightPx,
              ascentPx: dims.ascentPx,
            });
            markupOut += '\uFFFC';
            hasAnySvg = true;
          } else {
            markupOut += item?.fallbackPango ?? '';
          }
        } else {
          markupOut += item?.fallbackPango ?? '';
        }
        lastPos = i + 1;
      }
    }
    markupOut += src.slice(lastPos);

    if (!hasAnySvg) {
      return makeSimpleMarkupLabel(markupOut, raw, styleClass);
    }

    return new InlineRichTextArea({
      pangoMarkup: markupOut,
      shapes,
      fontSizePx: effLogicalFont,
      colorHex: spec.colorHex,
      bold: spec.bold,
      italic: spec.italic,
      styleClass: 'muta-md-inline-math-area',
    });
  };

  if (isMathJaxReady() || isMathJaxFailed()) {
    return buildInlineContent();
  }

  // First math encounter in session: show fallback immediately and upgrade once bundle loads
  const slot = new St.BoxLayout({ vertical: true, x_expand: true });
  slot.add_child(makeSimpleMarkupLabel(buildFallbackMarkup(parsed), raw, styleClass));
  ensureMathJaxLoaded().then((ok) => {
    if (!ok || slot.is_destroyed?.()) return;
    try {
      slot.destroy_all_children();
      slot.add_child(buildInlineContent());
    } catch {
      // Slot destroyed concurrently
    }
  });
  return slot;
}

interface AutoHScrollHandle {
  scroll: any;
  setLockedNever: (locked: boolean) => void;
  refresh: () => void;
}

/**
 * Horizontal-only St.ScrollView that keeps the horizontal scrollbar completely
 * hidden (`EXTERNAL`, 0px height) whenever the content fits, and only reveals
 * it (`ALWAYS`) when `hadjustment.upper > page_size + 2` (or child natural width
 * exceeds allocation width). Works around GNOME Shell's St.ScrollView showing
 * horizontal scrollbars unnecessarily under `AUTOMATIC`, and keeps built-in
 * `enable_mouse_scrolling` disabled so vertical wheel/touchpad scroll events
 * always propagate smoothly to the parent Chat ScrollView instead of snagging.
 */
function createAutoHScrollView(
  child: any,
  onOverflowChanged?: (overflowing: boolean) => void
): AutoHScrollHandle {
  const scroll = new St.ScrollView({
    style_class: 'muta-md-hscroll',
    x_expand: true,
    reactive: true,
    hscrollbar_policy: St.PolicyType.EXTERNAL,
    vscrollbar_policy: St.PolicyType.NEVER,
    overlay_scrollbars: false,
    enable_mouse_scrolling: false,
  });
  scroll.set_child(child);

  let lockedNever = false;
  let lastOverflow: boolean | null = null;
  let syncIdleId = 0;
  const sigIds: Array<[any, number]> = [];

  // St.ScrollBar's built-in scroll-event class handler unconditionally stops
  // propagation (even for vertical wheel/touchpad scrolling on a horizontal
  // scrollbar), trapping parent chat scroll whenever the pointer passes over
  // the scrollbar. Stop emission before StScrollBar's default handler runs so
  // scroll events bubble to `scroll` (for intentional horizontal scroll) and
  // then to the parent chat ScrollView for vertical scroll, while preserving
  // scrollbar click/drag interaction.
  const scrollBars: any[] = [];
  if (typeof scroll.get_children === 'function') {
    for (const c of scroll.get_children()) {
      if (c instanceof St.ScrollBar) scrollBars.push(c);
    }
  }
  if (scrollBars.length === 0) {
    const hbar = scroll.get_hscroll_bar?.();
    if (hbar) scrollBars.push(hbar);
  }
  for (const bar of scrollBars) {
    sigIds.push([
      bar,
      bar.connect('scroll-event', (actor: any) => {
        GObject.signal_stop_emission_by_name(actor, 'scroll-event');
        return Clutter.EVENT_PROPAGATE;
      }),
    ]);
  }

  // Handle ONLY intentional horizontal scrolling (left/right, Shift+wheel, or horizontal
  // smooth swipe) on hadjustment; let all vertical scrolling propagate to parent chat ScrollView.
  scroll.connect('scroll-event', (_actor: any, event: any) => {
    if (lockedNever || !lastOverflow) {
      return Clutter.EVENT_PROPAGATE;
    }
    const emulatedFlag = Clutter.EventFlags?.FLAG_POINTER_EMULATED ?? 0;
    if (emulatedFlag && (Number(event.get_flags?.() ?? 0) & emulatedFlag) !== 0) {
      return Clutter.EVENT_PROPAGATE;
    }
    const adj = scroll.hadjustment;
    if (!adj) return Clutter.EVENT_PROPAGATE;
    const upper = Number(adj.upper ?? 0);
    const pageSize = Number(adj.page_size ?? 0);
    const maxVal = Math.max(0, upper - pageSize);
    if (maxVal <= 1) return Clutter.EVENT_PROPAGATE;

    const step = Math.max(24, Number(adj.step_increment ?? 0) || 40);
    const dir = event.get_scroll_direction?.();
    const state = Number(event.get_state?.() ?? 0);
    const shiftHeld = (state & Clutter.ModifierType.SHIFT_MASK) !== 0;

    let deltaPx = 0;
    if (dir === Clutter.ScrollDirection.LEFT) {
      deltaPx = -step;
    } else if (dir === Clutter.ScrollDirection.RIGHT) {
      deltaPx = step;
    } else if (dir === Clutter.ScrollDirection.UP && shiftHeld) {
      deltaPx = -step;
    } else if (dir === Clutter.ScrollDirection.DOWN && shiftHeld) {
      deltaPx = step;
    } else if (dir === Clutter.ScrollDirection.SMOOTH) {
      const [dx, dy] = event.get_scroll_delta?.() ?? [0, 0];
      if (shiftHeld && Math.abs(dy) > 0.001) {
        deltaPx = dy * step;
      } else if (Math.abs(dx) > 0.001 && Math.abs(dx) > Math.abs(dy) * 1.15) {
        deltaPx = dx * step;
      } else {
        return Clutter.EVENT_PROPAGATE;
      }
    } else {
      return Clutter.EVENT_PROPAGATE;
    }

    adj.value = Math.max(0, Math.min(maxVal, Number(adj.value ?? 0) + deltaPx));
    return Clutter.EVENT_STOP;
  });

  const applySync = () => {
    syncIdleId = 0;
    if (scroll.is_destroyed?.() || child.is_destroyed?.()) return;
    if (lockedNever) {
      if (scroll.hscrollbar_policy !== St.PolicyType.NEVER) {
        scroll.hscrollbar_policy = St.PolicyType.NEVER;
      }
      return;
    }

    const hadj = scroll.hadjustment;
    const upper = Number(hadj?.upper ?? 0);
    const pageSize = Number(hadj?.page_size ?? 0);

    let overflowing = false;
    if (pageSize > 1) {
      overflowing = upper > pageSize + 2;
    } else {
      const box = scroll.get_allocation_box?.();
      const allocW = box ? box.get_width() : 0;
      if (allocW > 1) {
        const [, natW] = child.get_preferred_width(-1);
        overflowing = natW > allocW + 2;
      }
    }

    if (overflowing === lastOverflow) return;
    lastOverflow = overflowing;

    const targetPolicy = overflowing ? St.PolicyType.ALWAYS : St.PolicyType.EXTERNAL;
    if (scroll.hscrollbar_policy !== targetPolicy) {
      scroll.hscrollbar_policy = targetPolicy;
    }
    onOverflowChanged?.(overflowing);
  };

  const scheduleSync = () => {
    if (syncIdleId || scroll.is_destroyed?.()) return;
    syncIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
      applySync();
      return GLib.SOURCE_REMOVE;
    });
  };

  const hadj = scroll.hadjustment;
  if (hadj) {
    sigIds.push([hadj, hadj.connect('notify::upper', scheduleSync)]);
    sigIds.push([hadj, hadj.connect('notify::page-size', scheduleSync)]);
  }
  sigIds.push([scroll, scroll.connect('notify::allocation', scheduleSync)]);
  scroll.connect('destroy', () => {
    if (syncIdleId) {
      GLib.source_remove(syncIdleId);
      syncIdleId = 0;
    }
    for (const [obj, id] of sigIds) {
      try {
        obj.disconnect(id);
      } catch {
        // Already disposed
      }
    }
    sigIds.length = 0;
  });

  scheduleSync();

  return {
    scroll,
    setLockedNever: (locked: boolean) => {
      lockedNever = locked;
      lastOverflow = null;
      if (locked) {
        scroll.hscrollbar_policy = St.PolicyType.NEVER;
        onOverflowChanged?.(false);
      } else {
        scroll.hscrollbar_policy = St.PolicyType.EXTERNAL;
        scheduleSync();
      }
    },
    refresh: () => {
      lastOverflow = null;
      scheduleSync();
    },
  };
}

function attachCopyAction(btn: any, content: string, copyLabel: string, copiedLabel: string): void {
  btn.connect('clicked', () => {
    try {
      St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, content);
      btn.label = copiedLabel;
      GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1500, () => {
        try {
          if (!btn.is_destroyed?.()) btn.label = copyLabel;
        } catch {
          // Destroyed
        }
        return GLib.SOURCE_REMOVE;
      });
    } catch {
      btn.label = 'Err';
    }
  });
}

function buildDisplayMathBlock(tex: string, opts: Required<MarkdownRenderOptions>): any {
  const outer = new St.BoxLayout({
    vertical: true,
    style_class: 'muta-md-math-box',
    x_expand: true,
  });

  const topRow = new St.BoxLayout({ style_class: 'muta-md-math-header', x_expand: true });
  topRow.add_child(new St.Widget({ x_expand: true }));
  const copyBtn = new St.Button({
    label: opts.labels.copy || 'Copy',
    style_class: 'muta-md-copy-btn muta-md-math-copy-btn',
  });
  attachCopyAction(copyBtn, tex, opts.labels.copy || 'Copy', opts.labels.copied || 'Copied ✓');
  topRow.add_child(copyBtn);
  outer.add_child(topRow);

  const bodySlot = new St.BoxLayout({ vertical: true, x_expand: true });
  outer.add_child(bodySlot);

  const buildFallback = () => {
    const lbl = new St.Label({
      text: tex,
      style_class: 'muta-md-math-fallback',
      x_expand: true,
    });
    configureWrappedLabel(lbl, true);
    return lbl;
  };

  const buildSvgWidget = (): any => {
    const entry = renderMathSvgSync(tex, true);
    if (!entry || !entry.ok) {
      return buildFallback();
    }
    const handle = getMathRsvgHandle(entry, opts.theme.mathFgHex);
    if (!handle) {
      return buildFallback();
    }

    const scale = getStageScaleFactor();
    const dims = measureMathPixels(entry, opts.fontSize * scale, true);
    const padX = Math.max(4, Math.round(6 * scale));
    const padY = Math.max(4, Math.round(5 * scale));
    const drawW = dims.widthPx + padX * 2;
    const drawH = dims.heightPx + padY * 2;

    const area = new St.DrawingArea({
      style_class: 'muta-md-math-canvas',
      x_align: Clutter.ActorAlign.CENTER,
    });
    area.set_size(drawW, drawH);
    area.connect('repaint', (a: any) => {
      const cr = a.get_context();
      try {
        const vp = new Rsvg.Rectangle({
          x: padX,
          y: padY,
          width: dims.widthPx,
          height: dims.heightPx,
        });
        handle.render_document(cr, vp);
      } catch {
        // Ignore render error
      } finally {
        cr.$dispose?.();
      }
    });

    const inner = new St.BoxLayout({
      vertical: true,
      x_expand: true,
    });
    inner.add_child(area);
    const hscroll = createAutoHScrollView(inner, (overflowing) => {
      if (!area.is_destroyed?.()) {
        area.x_align = overflowing ? Clutter.ActorAlign.START : Clutter.ActorAlign.CENTER;
      }
    });
    return hscroll.scroll;
  };

  if (isMathJaxReady() || isMathJaxFailed()) {
    bodySlot.add_child(buildSvgWidget());
  } else {
    bodySlot.add_child(buildFallback());
    ensureMathJaxLoaded().then((ok) => {
      if (!ok || bodySlot.is_destroyed?.()) return;
      try {
        bodySlot.destroy_all_children();
        bodySlot.add_child(buildSvgWidget());
      } catch {
        // Destroyed concurrently
      }
    });
  }

  return outer;
}

function buildCodeBlock(lang: string, content: string, opts: Required<MarkdownRenderOptions>): any {
  const codeBox = new St.BoxLayout({
    vertical: true,
    style_class: 'muta-md-code-box',
    x_expand: true,
  });

  const topRow = new St.BoxLayout({ style_class: 'muta-md-code-header', x_expand: true });
  topRow.add_child(
    new St.Label({
      text: lang || 'text',
      style_class: 'muta-md-code-lang',
      x_expand: true,
      y_align: Clutter.ActorAlign.CENTER,
    })
  );

  let wrapped = false;
  const wrapBtn = new St.Button({
    label: opts.labels.wrap || 'Wrap',
    style_class: 'muta-md-copy-btn',
  });
  const copyBtn = new St.Button({
    label: opts.labels.copy || 'Copy',
    style_class: 'muta-md-copy-btn',
  });
  attachCopyAction(copyBtn, content, opts.labels.copy || 'Copy', opts.labels.copied || 'Copied ✓');

  topRow.add_child(wrapBtn);
  topRow.add_child(copyBtn);
  codeBox.add_child(topRow);

  const codeWrapBox = new St.BoxLayout({ vertical: true, x_expand: true });
  const codeLabel = new St.Label({
    text: content,
    style_class: 'muta-md-code-text',
    x_expand: true,
  });
  configureWrappedLabel(codeLabel, false);
  codeWrapBox.add_child(codeLabel);

  const hscroll = createAutoHScrollView(codeWrapBox);

  const applyHighlight = () => {
    const highlighted = highlightCodeToPangoSync(content, lang, opts.theme.isDark);
    if (!highlighted) return;
    try {
      codeLabel.clutter_text.set_markup(highlighted);
      hscroll.refresh();
    } catch {
      codeLabel.set_text(content);
    }
  };

  if (lang) {
    if (isHighlighterReady()) {
      applyHighlight();
    } else {
      ensureHighlighterLoaded().then((ok) => {
        if (!ok || codeLabel.is_destroyed?.()) return;
        applyHighlight();
      });
    }
  }

  wrapBtn.connect('clicked', () => {
    wrapped = !wrapped;
    wrapBtn.style_class = wrapped ? 'muta-md-copy-btn muta-md-copy-btn-active' : 'muta-md-copy-btn';
    codeLabel.clutter_text.line_wrap = wrapped;
    hscroll.setLockedNever(wrapped);
  });

  codeBox.add_child(hscroll.scroll);
  return codeBox;
}

const ALERT_META: Record<AlertKind, { icon: string; title: string; cls: string; titleCls: string }> = {
  NOTE: {
    icon: 'ℹ',
    title: 'Note',
    cls: 'muta-md-alert muta-md-alert-note',
    titleCls: 'muta-md-alert-title muta-md-alert-title-note',
  },
  TIP: {
    icon: '✦',
    title: 'Tip',
    cls: 'muta-md-alert muta-md-alert-tip',
    titleCls: 'muta-md-alert-title muta-md-alert-title-tip',
  },
  IMPORTANT: {
    icon: '◈',
    title: 'Important',
    cls: 'muta-md-alert muta-md-alert-important',
    titleCls: 'muta-md-alert-title muta-md-alert-title-important',
  },
  WARNING: {
    icon: '⚠',
    title: 'Warning',
    cls: 'muta-md-alert muta-md-alert-warning',
    titleCls: 'muta-md-alert-title muta-md-alert-title-warning',
  },
  CAUTION: {
    icon: '⛔',
    title: 'Caution',
    cls: 'muta-md-alert muta-md-alert-caution',
    titleCls: 'muta-md-alert-title muta-md-alert-title-caution',
  },
};

function buildTableBlock(
  headers: string[],
  alignments: Array<'left' | 'center' | 'right'>,
  rows: string[][],
  opts: Required<MarkdownRenderOptions>
): any {
  const colCount = Math.max(1, headers.length);
  const availW = Math.max(220, opts.contentWidth);
  const needsScroll = colCount >= 4;
  const minCellW = needsScroll
    ? Math.max(76, Math.round(opts.fontSize * 7.2))
    : Math.max(48, Math.floor((availW - 24) / colCount) - 10);
  const maxCellW = needsScroll
    ? Math.max(160, Math.round(availW * 0.62))
    : Math.max(120, Math.floor(availW * 0.85));

  const gridLayout = new Clutter.GridLayout({
    column_spacing: 6,
    row_spacing: 2,
    orientation: Clutter.Orientation.HORIZONTAL,
  });
  const grid = new St.Widget({
    layout_manager: gridLayout,
    style_class: 'muta-md-table-grid',
    x_expand: !needsScroll,
  });

  const makeCellBin = (
    rawText: string,
    align: 'left' | 'center' | 'right',
    isHeader: boolean,
    isAltRow: boolean
  ) => {
    const xAlign =
      align === 'center'
        ? Clutter.ActorAlign.CENTER
        : align === 'right'
          ? Clutter.ActorAlign.END
          : Clutter.ActorAlign.START;

    const cellCls = isHeader
      ? 'muta-md-table-head-cell'
      : isAltRow
        ? 'muta-md-table-cell-box muta-md-table-row-alt'
        : 'muta-md-table-cell-box';

    const bin = new St.Bin({
      style_class: cellCls,
      x_expand: true,
      x_align: xAlign,
      y_align: Clutter.ActorAlign.START,
    });
    if (needsScroll) {
      bin.set_style(`min-width: ${minCellW}px; max-width: ${maxCellW}px;`);
    } else {
      bin.set_style(`max-width: ${maxCellW}px;`);
    }
    const content = makeRichTextWidget(
      rawText,
      isHeader ? 'muta-md-table-head-text' : 'muta-md-table-cell',
      opts
    );
    if (content?.clutter_text) {
      content.x_expand = false;
    }
    bin.set_child(content);
    return bin;
  };

  for (let c = 0; c < colCount; c++) {
    gridLayout.attach(makeCellBin(headers[c] ?? '', alignments[c] ?? 'left', true, false), c, 0, 1, 1);
  }
  for (let r = 0; r < rows.length; r++) {
    const row = rows[r];
    for (let c = 0; c < colCount; c++) {
      gridLayout.attach(
        makeCellBin(row[c] ?? '', alignments[c] ?? 'left', false, r % 2 === 1),
        c,
        r + 1,
        1,
        1
      );
    }
  }

  const tblWrap = new St.BoxLayout({
    vertical: true,
    style_class: 'muta-md-table',
    x_expand: true,
  });

  const scrollChild = new St.BoxLayout({ vertical: true, x_expand: true });
  scrollChild.add_child(grid);
  const hscroll = createAutoHScrollView(scrollChild);
  tblWrap.add_child(hscroll.scroll);
  return tblWrap;
}

function appendBlocks(
  container: any,
  blocks: MdBlock[],
  opts: Required<MarkdownRenderOptions>,
  inQuote = false
): void {
  for (const block of blocks) {
    if (block.type === 'heading') {
      const lvl = Math.max(1, Math.min(6, block.level));
      const cls = `muta-md-h${lvl}`;
      container.add_child(makeRichTextWidget(block.text, cls, opts));
    } else if (block.type === 'paragraph') {
      container.add_child(
        makeRichTextWidget(block.text, inQuote ? 'muta-md-quote-text' : 'muta-chat-text', opts)
      );
    } else if (block.type === 'hr') {
      container.add_child(new St.Widget({ style_class: 'muta-md-hr', x_expand: true }));
    } else if (block.type === 'math') {
      container.add_child(buildDisplayMathBlock(block.tex, opts));
    } else if (block.type === 'quote') {
      const qBox = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-md-quote',
        x_expand: true,
      });
      appendBlocks(qBox, block.blocks, opts, true);
      container.add_child(qBox);
    } else if (block.type === 'alert') {
      const meta = ALERT_META[block.kind] ?? ALERT_META.NOTE;
      const aBox = new St.BoxLayout({
        vertical: true,
        style_class: meta.cls,
        x_expand: true,
      });
      const head = new St.Label({
        text: `${meta.icon} ${meta.title}`,
        style_class: meta.titleCls,
        x_expand: true,
      });
      aBox.add_child(head);
      if (block.blocks.length > 0) {
        appendBlocks(aBox, block.blocks, opts, false);
      }
      container.add_child(aBox);
    } else if (block.type === 'list') {
      const listBox = new St.BoxLayout({
        vertical: true,
        style_class: 'muta-md-list',
        x_expand: true,
      });
      for (const item of block.items) {
        const row = new St.BoxLayout({ style_class: 'muta-md-list-row', x_expand: true });
        if (item.indent > 0) {
          row.set_style(`padding-left: ${item.indent * 14}px;`);
        }

        if (item.task) {
          const isDone = item.task === 'checked';
          const chk = new St.Label({
            text: isDone ? '☑' : '☐',
            style_class: isDone ? 'muta-md-task-box-checked' : 'muta-md-task-box',
            y_align: Clutter.ActorAlign.START,
          });
          row.add_child(chk);
          row.add_child(
            makeRichTextWidget(item.text, isDone ? 'muta-md-task-done' : 'muta-chat-text', opts)
          );
        } else {
          const bullet = new St.Label({
            text: item.marker,
            style_class: 'muta-md-list-marker',
            y_align: Clutter.ActorAlign.START,
          });
          row.add_child(bullet);
          row.add_child(makeRichTextWidget(item.text, 'muta-chat-text', opts));
        }
        listBox.add_child(row);
      }
      container.add_child(listBox);
    } else if (block.type === 'code') {
      container.add_child(buildCodeBlock(block.lang, block.content, opts));
    } else if (block.type === 'table') {
      container.add_child(buildTableBlock(block.headers, block.alignments, block.rows, opts));
    }
  }
}

/** Render parsed Markdown blocks into a GNOME Shell St.BoxLayout widget. */
export function renderMarkdownWidget(markdown: string, options: MarkdownRenderOptions = {}): any {
  const opts: Required<MarkdownRenderOptions> = {
    fontSize: Math.max(10, Math.min(20, Math.round(options.fontSize || 12))),
    contentWidth: Math.max(200, Math.round(options.contentWidth || 320)),
    theme: options.theme || DEFAULT_DARK_THEME,
    labels: {
      copy: options.labels?.copy || 'Copy',
      copied: options.labels?.copied || 'Copied ✓',
      wrap: options.labels?.wrap || 'Wrap',
    },
  };

  const container = new St.BoxLayout({
    vertical: true,
    style_class: 'muta-md-root',
    x_expand: true,
  });

  const blocks = parseMarkdownBlocks(markdown);
  if (blocks.length === 0) {
    container.add_child(makeRichTextWidget(markdown, 'muta-chat-text', opts));
    return container;
  }

  appendBlocks(container, blocks, opts, false);
  return container;
}
