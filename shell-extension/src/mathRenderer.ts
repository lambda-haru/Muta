import Rsvg from 'gi://Rsvg';

export interface MathSvgOk {
  ok: true;
  svg: string;
  widthEx: number;
  heightEx: number;
  valignEx: number;
  ascentRatio: number;
}

export interface MathSvgErr {
  ok: false;
  reason: string;
}

export type MathSvgEntry = MathSvgOk | MathSvgErr;

const MAX_TEX_LENGTH = 4096;
const DISALLOWED_TEX_RE =
  /\\(?:def|gdef|edef|xdef|let|futurelet|newcommand|renewcommand|providecommand|input|include|write|openin|openout|read|catcode|expandafter|csname|href|class|style|cssId)\b/;
const MAX_SVG_CACHE = 256;
const MAX_HANDLE_CACHE = 256;
const MAX_PIXEL_WIDTH = 2400;
const MAX_PIXEL_HEIGHT = 1200;

type RenderFn = (tex: string, display?: boolean) => {
  svg: string;
  widthEx: number;
  heightEx: number;
  valignEx: number;
  ascentRatio: number;
};

let _renderTexToSvg: RenderFn | null = null;
let _loadPromise: Promise<boolean> | null = null;
let _loadFailed = false;

const _svgCache = new Map<string, MathSvgEntry>();
const _handleCache = new Map<string, any>();
const _encoder = new TextEncoder();

function lruGet<K, V>(map: Map<K, V>, key: K): V | undefined {
  const val = map.get(key);
  if (val !== undefined) {
    map.delete(key);
    map.set(key, val);
  }
  return val;
}

function lruSet<K, V>(map: Map<K, V>, key: K, value: V, maxSize: number): void {
  if (map.has(key)) {
    map.delete(key);
  } else if (map.size >= maxSize) {
    const oldest = map.keys().next().value;
    if (oldest !== undefined) map.delete(oldest);
  }
  map.set(key, value);
}

/** Whether the bundled MathJax TeX->SVG module has finished lazy loading. */
export function isMathJaxReady(): boolean {
  return _renderTexToSvg !== null;
}

/** Whether loading the MathJax bundle permanently failed. */
export function isMathJaxFailed(): boolean {
  return _loadFailed;
}

/** Lazy-load the bundled MathJax SVG engine once per session. */
export function ensureMathJaxLoaded(): Promise<boolean> {
  if (_renderTexToSvg !== null) return Promise.resolve(true);
  if (_loadFailed) return Promise.resolve(false);
  if (_loadPromise) return _loadPromise;

  _loadPromise = import('./vendor/mathjax-svg.js')
    .then((mod) => {
      if (typeof mod?.renderTexToSvg === 'function') {
        _renderTexToSvg = mod.renderTexToSvg;
        return true;
      }
      _loadFailed = true;
      return false;
    })
    .catch((err) => {
      _loadFailed = true;
      try {
        logError(err, 'Muta: Failed to lazy-load MathJax SVG bundle');
      } catch {
        // Ignore outside GNOME Shell
      }
      return false;
    })
    .finally(() => {
      _loadPromise = null;
    });

  return _loadPromise;
}

/**
 * Synchronously render TeX to cached SVG metadata.
 * Returns `null` if MathJax has not finished lazy-loading yet.
 */
export function renderMathSvgSync(tex: string, display: boolean): MathSvgEntry | null {
  const trimmed = tex.trim();
  if (!trimmed) return { ok: false, reason: 'empty' };
  if (trimmed.length > MAX_TEX_LENGTH) {
    return { ok: false, reason: 'too_long' };
  }
  if (DISALLOWED_TEX_RE.test(trimmed)) {
    return { ok: false, reason: 'disallowed_command' };
  }

  const key = `${display ? 'D' : 'I'}:${trimmed}`;
  const cached = lruGet(_svgCache, key);
  if (cached !== undefined) return cached;

  if (_renderTexToSvg === null) {
    return null;
  }

  try {
    const res = _renderTexToSvg(trimmed, display);
    const entry: MathSvgOk = {
      ok: true,
      svg: res.svg,
      widthEx: res.widthEx,
      heightEx: res.heightEx,
      valignEx: res.valignEx,
      ascentRatio: res.ascentRatio,
    };
    lruSet(_svgCache, key, entry, MAX_SVG_CACHE);
    return entry;
  } catch (err) {
    const entry: MathSvgErr = { ok: false, reason: String(err) };
    lruSet(_svgCache, key, entry, MAX_SVG_CACHE);
    return entry;
  }
}

/**
 * Inject explicit foreground color and fallback font-family into a MathJax SVG string
 * without duplicating the `style` attribute on `<svg>`.
 */
export function applySvgStyle(svg: string, colorHex: string): string {
  const prefix = `color:${colorHex};font-family:sans-serif;`;
  const openTagEnd = svg.indexOf('>');
  if (openTagEnd < 0) return svg;
  const openTag = svg.slice(0, openTagEnd + 1);
  const rest = svg.slice(openTagEnd + 1);

  if (/\bstyle="/.test(openTag)) {
    return openTag.replace(/\bstyle="/, `style="${prefix}`) + rest;
  }
  return openTag.replace('<svg', `<svg style="${prefix}"`) + rest;
}

/** Compile and cache an `Rsvg.Handle` for a rendered MathJax SVG + theme color. */
export function getMathRsvgHandle(entry: MathSvgOk, colorHex = '#e2e8f0'): any | null {
  const cacheKey = `${colorHex}|${entry.svg}`;
  const cached = lruGet(_handleCache, cacheKey);
  if (cached) return cached;

  try {
    const styledSvg = applySvgStyle(entry.svg, colorHex);
    const bytes = _encoder.encode(styledSvg);
    const handle = Rsvg.Handle.new_from_data(bytes);
    lruSet(_handleCache, cacheKey, handle, MAX_HANDLE_CACHE);
    return handle;
  } catch (err) {
    try {
      logError(err, 'Muta: Failed to parse MathJax SVG via librsvg');
    } catch {
      // Ignore outside GNOME Shell
    }
    return null;
  }
}

/**
 * Compute pixel dimensions and baseline ascent for a MathJax SVG at the given UI font size.
 * Clamps extreme aspect ratios/sizes so Cairo surfaces stay bounded.
 */
export function measureMathPixels(
  entry: MathSvgOk,
  fontSizePx: number,
  display: boolean
): { widthPx: number; heightPx: number; ascentPx: number } {
  const exPx = Math.max(5, fontSizePx * (display ? 0.56 : 0.5));
  let widthPx = Math.max(4, Math.ceil(entry.widthEx * exPx));
  let heightPx = Math.max(Math.ceil(fontSizePx * 0.9), Math.ceil(entry.heightEx * exPx));

  if (widthPx > MAX_PIXEL_WIDTH || heightPx > MAX_PIXEL_HEIGHT) {
    const scale = Math.min(MAX_PIXEL_WIDTH / widthPx, MAX_PIXEL_HEIGHT / heightPx);
    widthPx = Math.max(4, Math.round(widthPx * scale));
    heightPx = Math.max(4, Math.round(heightPx * scale));
  }

  // MathJax viewBox has baseline at y = 0, so ascentRatio = (-minY) / vbH
  const ascentPx = Math.round(heightPx * entry.ascentRatio);
  return { widthPx, heightPx, ascentPx };
}
