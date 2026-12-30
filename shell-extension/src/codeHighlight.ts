import { escapePango } from './markdownParser.js';

const MAX_HIGHLIGHT_CHARS = 32768;
const MAX_HL_CACHE = 128;

type HighlightFn = (code: string, rawLang: string) => string | null;

let _highlightToHtml: HighlightFn | null = null;
let _loadPromise: Promise<boolean> | null = null;
let _loadFailed = false;

const _hlCache = new Map<string, string>();

/** GNOME HIG / Adwaita Dark Pango styles for highlight.js token classes. */
const DARK_TOKEN_STYLE_MAP: Record<string, string> = {
  comment: 'foreground="#9a9996" style="italic"',
  quote: 'foreground="#9a9996" style="italic"',
  keyword: 'foreground="#dc8add"',
  'selector-tag': 'foreground="#dc8add"',
  'meta-keyword': 'foreground="#dc8add"',
  string: 'foreground="#8ff0a4"',
  regexp: 'foreground="#57e389"',
  doctag: 'foreground="#c061cb"',
  number: 'foreground="#ffa348"',
  literal: 'foreground="#ffa348"',
  title: 'foreground="#99c1f1"',
  section: 'foreground="#99c1f1" weight="bold"',
  built_in: 'foreground="#62a0ea"',
  type: 'foreground="#62a0ea"',
  attr: 'foreground="#99c1f1"',
  attribute: 'foreground="#99c1f1"',
  property: 'foreground="#99c1f1"',
  variable: 'foreground="#f6f6f7"',
  'template-variable': 'foreground="#99c1f1"',
  params: 'foreground="#deddda"',
  meta: 'foreground="#c061cb"',
  symbol: 'foreground="#ff7b63"',
  bullet: 'foreground="#ff7b63"',
  link: 'foreground="#99c1f1" underline="single"',
  tag: 'foreground="#9a9996"',
  name: 'foreground="#62a0ea"',
  selector: 'foreground="#62a0ea"',
  'selector-class': 'foreground="#99c1f1"',
  'selector-id': 'foreground="#62a0ea"',
  addition: 'foreground="#8ff0a4" background="#183524"',
  deletion: 'foreground="#ff7b63" background="#3d1a1d"',
  emphasis: 'style="italic"',
  strong: 'weight="bold"',
  formula: 'foreground="#99c1f1"',
  subst: 'foreground="#f6f6f7"',
};

/** GNOME HIG / Adwaita Light Pango styles for highlight.js token classes. */
const LIGHT_TOKEN_STYLE_MAP: Record<string, string> = {
  comment: 'foreground="#5e5c64" style="italic"',
  quote: 'foreground="#5e5c64" style="italic"',
  keyword: 'foreground="#813d9c"',
  'selector-tag': 'foreground="#813d9c"',
  'meta-keyword': 'foreground="#813d9c"',
  string: 'foreground="#1f7a4c"',
  regexp: 'foreground="#1b7f5a"',
  doctag: 'foreground="#613583"',
  number: 'foreground="#c64600"',
  literal: 'foreground="#c64600"',
  title: 'foreground="#1a5fb4"',
  section: 'foreground="#1a5fb4" weight="bold"',
  built_in: 'foreground="#1c71d8"',
  type: 'foreground="#1c71d8"',
  attr: 'foreground="#1a5fb4"',
  attribute: 'foreground="#1a5fb4"',
  property: 'foreground="#1a5fb4"',
  variable: 'foreground="#222226"',
  'template-variable': 'foreground="#1a5fb4"',
  params: 'foreground="#3d3846"',
  meta: 'foreground="#613583"',
  symbol: 'foreground="#a51d2d"',
  bullet: 'foreground="#a51d2d"',
  link: 'foreground="#1c71d8" underline="single"',
  tag: 'foreground="#5e5c64"',
  name: 'foreground="#1c71d8"',
  selector: 'foreground="#1c71d8"',
  'selector-class': 'foreground="#1a5fb4"',
  'selector-id': 'foreground="#1c71d8"',
  addition: 'foreground="#1f7a4c" background="#d7f5e3"',
  deletion: 'foreground="#a51d2d" background="#fadce0"',
  emphasis: 'style="italic"',
  strong: 'weight="bold"',
  formula: 'foreground="#1a5fb4"',
  subst: 'foreground="#222226"',
};

function resolveSpanAttrs(classAttr: string, isDark: boolean): string | null {
  const tokenMap = isDark ? DARK_TOKEN_STYLE_MAP : LIGHT_TOKEN_STYLE_MAP;
  const classes = classAttr.split(/\s+/).filter(Boolean);
  for (const cls of classes) {
    if (!cls.startsWith('hljs-')) continue;
    const token = cls.slice(5);
    if (tokenMap[token]) return tokenMap[token];
  }
  // Check secondary sub-classes like `function_`, `class_`
  if (classes.includes('function_')) return isDark ? 'foreground="#99c1f1"' : 'foreground="#1a5fb4"';
  if (classes.includes('class_')) return isDark ? 'foreground="#62a0ea"' : 'foreground="#1c71d8"';
  return null;
}

/**
 * Convert highlight.js HTML output (`<span class="hljs-...">...</span>` + HTML entities)
 * into strictly balanced, XML-safe Pango markup.
 */
export function hljsHtmlToPango(html: string, isDark = true): string {
  // Normalize HTML entities not in XML's core 5 (or keep &amp;/&lt;/&gt; intact)
  const normalized = html
    .replace(/&#x27;/g, "'")
    .replace(/&#39;/g, "'")
    .replace(/&quot;/g, '"');

  const tagRe = /<(\/?)span(?:\s+class="([^"]*)")?\s*>/g;
  const openStack: boolean[] = [];
  let out = '';
  let lastIdx = 0;
  let match: RegExpExecArray | null;

  while ((match = tagRe.exec(normalized)) !== null) {
    if (match.index > lastIdx) {
      out += normalized.slice(lastIdx, match.index);
    }
    const isClose = match[1] === '/';
    if (!isClose) {
      const attrs = resolveSpanAttrs(match[2] || '', isDark);
      if (attrs) {
        out += `<span ${attrs}>`;
        openStack.push(true);
      } else {
        openStack.push(false);
      }
    } else {
      const emitted = openStack.pop();
      if (emitted) {
        out += '</span>';
      }
    }
    lastIdx = match.index + match[0].length;
  }

  if (lastIdx < normalized.length) {
    out += normalized.slice(lastIdx);
  }

  // Close any unclosed spans defensively
  while (openStack.length > 0) {
    if (openStack.pop()) out += '</span>';
  }

  return out;
}

export function isHighlighterReady(): boolean {
  return _highlightToHtml !== null;
}

export function ensureHighlighterLoaded(): Promise<boolean> {
  if (_highlightToHtml !== null) return Promise.resolve(true);
  if (_loadFailed) return Promise.resolve(false);
  if (_loadPromise) return _loadPromise;

  _loadPromise = import('./vendor/hljs-bundle.js')
    .then((mod) => {
      if (typeof mod?.highlightToHtml === 'function') {
        _highlightToHtml = mod.highlightToHtml;
        return true;
      }
      _loadFailed = true;
      return false;
    })
    .catch((err) => {
      _loadFailed = true;
      try {
        logError(err, 'Muta: Failed to lazy-load highlight.js bundle');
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
 * Synchronously highlight code into Pango markup if the bundle is loaded.
 * Returns `null` if the language is unsupported/empty, code is too large,
 * or the highlighter bundle has not finished loading yet.
 */
export function highlightCodeToPangoSync(
  code: string,
  lang: string,
  isDark = true
): string | null {
  const cleanLang = (lang || '').trim().toLowerCase();
  if (!cleanLang || cleanLang === 'text' || cleanLang === 'txt' || cleanLang === 'plaintext') {
    return null;
  }
  if (!code || code.length > MAX_HIGHLIGHT_CHARS) {
    return null;
  }

  const key = `${isDark ? 'D' : 'L'}:${cleanLang}:${code}`;
  const cached = _hlCache.get(key);
  if (cached !== undefined) {
    _hlCache.delete(key);
    _hlCache.set(key, cached);
    return cached;
  }

  if (_highlightToHtml === null) {
    return null;
  }

  try {
    const html = _highlightToHtml(code, cleanLang);
    if (!html) return null;
    const pango = hljsHtmlToPango(html, isDark);
    if (_hlCache.size >= MAX_HL_CACHE) {
      const oldest = _hlCache.keys().next().value;
      if (oldest !== undefined) _hlCache.delete(oldest);
    }
    _hlCache.set(key, pango);
    return pango;
  } catch {
    return escapePango(code);
  }
}
