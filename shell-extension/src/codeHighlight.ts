import { escapePango } from './markdownParser.js';

const MAX_HIGHLIGHT_CHARS = 32768;
const MAX_HL_CACHE = 128;

type HighlightFn = (code: string, rawLang: string) => string | null;

let _highlightToHtml: HighlightFn | null = null;
let _loadPromise: Promise<boolean> | null = null;
let _loadFailed = false;

const _hlCache = new Map<string, string>();

/** Cohesive dark-theme Pango styles for highlight.js token classes. */
const TOKEN_STYLE_MAP: Record<string, string> = {
  comment: 'foreground="#64748b" style="italic"',
  quote: 'foreground="#64748b" style="italic"',
  keyword: 'foreground="#c084fc"',
  'selector-tag': 'foreground="#c084fc"',
  'meta-keyword': 'foreground="#c084fc"',
  string: 'foreground="#86efac"',
  regexp: 'foreground="#6ee7b7"',
  doctag: 'foreground="#a78bfa"',
  number: 'foreground="#fbbf24"',
  literal: 'foreground="#fbbf24"',
  title: 'foreground="#60a5fa"',
  section: 'foreground="#60a5fa" weight="bold"',
  built_in: 'foreground="#38bdf8"',
  type: 'foreground="#38bdf8"',
  attr: 'foreground="#7dd3fc"',
  attribute: 'foreground="#7dd3fc"',
  property: 'foreground="#7dd3fc"',
  variable: 'foreground="#e2e8f0"',
  'template-variable': 'foreground="#7dd3fc"',
  params: 'foreground="#cbd5e1"',
  meta: 'foreground="#a78bfa"',
  symbol: 'foreground="#f472b6"',
  bullet: 'foreground="#f472b6"',
  link: 'foreground="#60a5fa" underline="single"',
  tag: 'foreground="#94a3b8"',
  name: 'foreground="#38bdf8"',
  selector: 'foreground="#38bdf8"',
  'selector-class': 'foreground="#7dd3fc"',
  'selector-id': 'foreground="#60a5fa"',
  addition: 'foreground="#4ade80" background="#052e16"',
  deletion: 'foreground="#f87171" background="#450a0a"',
  emphasis: 'style="italic"',
  strong: 'weight="bold"',
  formula: 'foreground="#bae6fd"',
  subst: 'foreground="#e2e8f0"',
};

function resolveSpanAttrs(classAttr: string): string | null {
  const classes = classAttr.split(/\s+/).filter(Boolean);
  for (const cls of classes) {
    if (!cls.startsWith('hljs-')) continue;
    const token = cls.slice(5);
    if (TOKEN_STYLE_MAP[token]) return TOKEN_STYLE_MAP[token];
  }
  // Check secondary sub-classes like `function_`, `class_`
  if (classes.includes('function_')) return 'foreground="#60a5fa"';
  if (classes.includes('class_')) return 'foreground="#38bdf8"';
  return null;
}

/**
 * Convert highlight.js HTML output (`<span class="hljs-...">...</span>` + HTML entities)
 * into strictly balanced, XML-safe Pango markup.
 */
export function hljsHtmlToPango(html: string): string {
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
      const attrs = resolveSpanAttrs(match[2] || '');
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
export function highlightCodeToPangoSync(code: string, lang: string): string | null {
  const cleanLang = (lang || '').trim().toLowerCase();
  if (!cleanLang || cleanLang === 'text' || cleanLang === 'txt' || cleanLang === 'plaintext') {
    return null;
  }
  if (!code || code.length > MAX_HIGHLIGHT_CHARS) {
    return null;
  }

  const key = `${cleanLang}:${code}`;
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
    const pango = hljsHtmlToPango(html);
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
