import {
  escapePangoXml,
  isComplexMath,
  simpleTexToPango,
  texToFallbackPango,
} from './mathUnicode.js';
import { DEFAULT_DARK_THEME, type SidebarThemePalette } from './theme.js';

export type TableAlign = 'left' | 'center' | 'right';
export type AlertKind = 'NOTE' | 'TIP' | 'IMPORTANT' | 'WARNING' | 'CAUTION';

export interface MdListItem {
  marker: string;
  ordered: boolean;
  indent: number;
  task?: 'checked' | 'unchecked';
  text: string;
}

export type MdBlock =
  | { type: 'heading'; level: number; text: string }
  | { type: 'code'; lang: string; content: string }
  | { type: 'math'; tex: string }
  | { type: 'list'; items: MdListItem[] }
  | { type: 'quote'; blocks: MdBlock[] }
  | { type: 'alert'; kind: AlertKind; blocks: MdBlock[] }
  | { type: 'table'; headers: string[]; alignments: TableAlign[]; rows: string[][] }
  | { type: 'hr' }
  | { type: 'paragraph'; text: string };

export interface InlineComplexMath {
  id: number;
  tex: string;
  fallbackPango: string;
}

export interface ParsedInline {
  /** Pango markup string. Each complex math item is placed as `\uFFFC` in exact order. */
  pangoMarkup: string;
  complexMaths: InlineComplexMath[];
}

/** Escape XML special characters for safe Pango markup. */
export function escapePango(text: string): string {
  return escapePangoXml(text);
}

const ESCAPABLE_CHARS = new Set(['\\', '`', '*', '_', '{', '}', '[', ']', '(', ')', '#', '+', '-', '.', '!', '|', '~', '$']);

/** Find closing `$` for an inline math span starting right after the opening `$` at `openIdx`. */
function findInlineDollarClose(raw: string, openIdx: number): number {
  const afterOpen = raw[openIdx + 1];
  // Opening `$` cannot be followed by whitespace or another `$` (handled as `$$`)
  if (!afterOpen || afterOpen === ' ' || afterOpen === '\t' || afterOpen === '\n' || afterOpen === '$') {
    return -1;
  }
  // Avoid postfix currency like `100$ + 200$`
  const beforeOpen = openIdx > 0 ? raw[openIdx - 1] : '';
  if (beforeOpen && /[0-9]/.test(beforeOpen)) {
    return -1;
  }

  let i = openIdx + 1;
  while (i < raw.length) {
    const ch = raw[i];
    if (ch === '\\') {
      i += 2;
      continue;
    }
    // Inline math cannot cross a blank line
    if (ch === '\n' && raw[i + 1] === '\n') {
      return -1;
    }
    if (ch === '$') {
      const prev = raw[i - 1];
      const next = raw[i + 1] ?? '';
      // Closing `$` cannot be preceded by whitespace
      if (prev === ' ' || prev === '\t' || prev === '\n') {
        return -1;
      }
      // Closing `$` followed by digit -> currency like `$100 and $200`
      if (/[0-9]/.test(next)) {
        return -1;
      }
      // Guard shell paths / env assignments like `$HOME/$USER`, `$PATH:$HOME`, `a=$X b=$Y`
      if ((prev === '/' || prev === ':' || prev === '=') && /[A-Z_]/.test(next)) {
        return -1;
      }
      if (i > openIdx + 1) {
        return i;
      }
      return -1;
    }
    i++;
  }
  return -1;
}

/** Find closing `\)` for `\(...\)` starting at `\` of `\(`. */
function findInlineParenMathClose(raw: string, openIdx: number): number {
  let i = openIdx + 2;
  while (i < raw.length - 1) {
    if (raw[i] === '\n' && raw[i + 1] === '\n') return -1;
    if (raw[i] === '\\' && raw[i + 1] === ')') {
      return i;
    }
    if (raw[i] === '\\') {
      i += 2;
      continue;
    }
    i++;
  }
  return -1;
}

/** Find closing `$$` for inline `$$...$$` starting at first `$` of opening `$$`. */
function findInlineDoubleDollarClose(raw: string, openIdx: number): number {
  let i = openIdx + 2;
  while (i < raw.length - 1) {
    if (raw[i] === '\\') {
      i += 2;
      continue;
    }
    if (raw[i] === '$' && raw[i + 1] === '$') {
      return i;
    }
    i++;
  }
  return -1;
}

/**
 * Parse inline Markdown (`code`, math `$...$`/`\(...\)`, **bold**, *italic*, _italic_,
 * ~~strike~~, [label](url), escapes) into Pango markup plus an ordered list of complex
 * inline math formulas marked by `\uFFFC` placeholders.
 */
export function parseInlineMarkdown(
  rawInput: string,
  theme: SidebarThemePalette = DEFAULT_DARK_THEME
): ParsedInline {
  // Strip NUL and sanitize literal U+FFFC so untrusted input cannot forge placeholders
  const raw = rawInput.replace(/\u0000/g, '').replace(/\uFFFC/g, '\uFFFD');
  const complexMaths: InlineComplexMath[] = [];
  const placeholders: string[] = [];

  const pushPlaceholder = (markup: string): string => {
    const idx = placeholders.length;
    placeholders.push(markup);
    return `\u0000TOK${idx}\u0000`;
  };

  // Phase 1: Single-pass scanner for code spans, escapes, and inline math so their
  // internals are completely protected from emphasis / link regexes.
  let protectedText = '';
  let i = 0;

  while (i < raw.length) {
    const ch = raw[i];

    // 1a. Backtick code spans (supports 1+ backticks per CommonMark)
    if (ch === '`') {
      let tickLen = 1;
      while (raw[i + tickLen] === '`') tickLen++;
      const delim = '`'.repeat(tickLen);
      let closeIdx = raw.indexOf(delim, i + tickLen);
      while (closeIdx !== -1) {
        // Ensure exact run length match
        const beforeOk = raw[closeIdx - 1] !== '`';
        const afterOk = raw[closeIdx + tickLen] !== '`';
        if (beforeOk && afterOk) break;
        closeIdx = raw.indexOf(delim, closeIdx + 1);
      }
      if (closeIdx !== -1) {
        let code = raw.slice(i + tickLen, closeIdx);
        if (code.length >= 2 && code.startsWith(' ') && code.endsWith(' ') && /[^ ]/.test(code)) {
          code = code.slice(1, -1);
        }
        protectedText += pushPlaceholder(
          `<tt><span background="${theme.inlineCodeBgHex}" foreground="${theme.inlineCodeFgHex}">\u2009${escapePango(code)}\u2009</span></tt>`
        );
        i = closeIdx + tickLen;
        continue;
      }
      protectedText += delim;
      i += tickLen;
      continue;
    }

    // 1b. Inline `\(...\)` math
    if (ch === '\\' && raw[i + 1] === '(') {
      const closeIdx = findInlineParenMathClose(raw, i);
      if (closeIdx !== -1) {
        const tex = raw.slice(i + 2, closeIdx).trim();
        if (tex) {
          if (isComplexMath(tex)) {
            const id = complexMaths.length;
            complexMaths.push({ id, tex, fallbackPango: texToFallbackPango(tex, theme) });
            protectedText += pushPlaceholder('\uFFFC');
          } else {
            protectedText += pushPlaceholder(simpleTexToPango(tex, theme));
          }
          i = closeIdx + 2;
          continue;
        }
      }
    }

    // 1c. Backslash escapes (`\$`, `\*`, `\_`, `` \` ``, etc.)
    if (ch === '\\' && i + 1 < raw.length && ESCAPABLE_CHARS.has(raw[i + 1])) {
      protectedText += pushPlaceholder(escapePango(raw[i + 1]));
      i += 2;
      continue;
    }

    // 1d. Inline `$$...$$` math inside a line
    if (ch === '$' && raw[i + 1] === '$') {
      const closeIdx = findInlineDoubleDollarClose(raw, i);
      if (closeIdx !== -1) {
        const tex = raw.slice(i + 2, closeIdx).trim();
        if (tex) {
          const id = complexMaths.length;
          complexMaths.push({ id, tex, fallbackPango: texToFallbackPango(tex, theme) });
          protectedText += pushPlaceholder('\uFFFC');
          i = closeIdx + 2;
          continue;
        }
      }
    }

    // 1e. Inline `$...$` math
    if (ch === '$') {
      const closeIdx = findInlineDollarClose(raw, i);
      if (closeIdx !== -1) {
        const tex = raw.slice(i + 1, closeIdx).trim();
        if (tex) {
          if (isComplexMath(tex)) {
            const id = complexMaths.length;
            complexMaths.push({ id, tex, fallbackPango: texToFallbackPango(tex, theme) });
            protectedText += pushPlaceholder('\uFFFC');
          } else {
            protectedText += pushPlaceholder(simpleTexToPango(tex, theme));
          }
          i = closeIdx + 1;
          continue;
        }
      }
    }

    protectedText += ch;
    i++;
  }

  // Phase 2: Escape remaining plain text for XML/Pango safety
  let text = escapePango(protectedText);

  // Phase 3: Inline links `[label](url)` (visual styling)
  text = text.replace(
    /\[([^\]]+)\]\(([^)\s]+)\)/g,
    `<span foreground="${theme.linkFgHex}" underline="single">$1</span>`
  );

  // Phase 4: Bold + Italic (`***text***`)
  text = text.replace(/\*\*\*([^*\n]+)\*\*\*/g, '<b><i>$1</i></b>');

  // Phase 5: Bold (`**text**` or `__text__`)
  text = text.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
  text = text.replace(/(^|[\s(「『（])__([^_\n]+)__(?=$|[\s).,!?」』）])/g, '$1<b>$2</b>');

  // Phase 6: Italic (`*text*` or `_text_`)
  text = text.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, '$1<i>$2</i>');
  text = text.replace(/(^|[\s(「『（])_([^_\n]+)_(?=$|[\s).,!?」』）])/g, '$1<i>$2</i>');

  // Phase 7: Strikethrough (`~~text~~`)
  text = text.replace(/~~([^~\n]+)~~/g, '<s>$1</s>');

  // Phase 8: Restore protected tokens (code spans, escapes, inline math)
  text = text.replace(/\u0000TOK(\d+)\u0000/g, (_m, idx: string) => placeholders[Number(idx)] ?? '');

  return { pangoMarkup: text, complexMaths };
}

/**
 * Convert inline Markdown to a pure Pango markup string.
 * Complex inline math placeholders are replaced with their monospace fallback markup.
 */
export function inlineMarkdownToPango(
  raw: string,
  theme: SidebarThemePalette = DEFAULT_DARK_THEME
): string {
  const parsed = parseInlineMarkdown(raw, theme);
  if (parsed.complexMaths.length === 0) {
    return parsed.pangoMarkup;
  }
  let idx = 0;
  return parsed.pangoMarkup.replace(/\uFFFC/g, () => {
    const item = parsed.complexMaths[idx++];
    return item ? item.fallbackPango : '';
  });
}

/**
 * Split a Markdown table row into cells while respecting inline code spans,
 * inline math (`$|x|$`), and escaped pipes (`\|`).
 */
export function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  // Strip unescaped trailing `|`
  if (trimmed.endsWith('|') && !trimmed.endsWith('\\|')) {
    trimmed = trimmed.slice(0, -1);
  }

  const cells: string[] = [];
  let current = '';
  let i = 0;
  let inCodeTicks = 0;
  let inMathDollar = false;

  while (i < trimmed.length) {
    const ch = trimmed[i];

    // Toggle backtick code spans
    if (ch === '`') {
      let run = 1;
      while (trimmed[i + run] === '`') run++;
      if (inCodeTicks === 0) {
        inCodeTicks = run;
      } else if (inCodeTicks === run) {
        inCodeTicks = 0;
      }
      current += trimmed.slice(i, i + run);
      i += run;
      continue;
    }

    if (inCodeTicks === 0 && ch === '\\' && i + 1 < trimmed.length) {
      if (trimmed[i + 1] === '|') {
        current += '|';
        i += 2;
        continue;
      }
      current += trimmed.slice(i, i + 2);
      i += 2;
      continue;
    }

    if (inCodeTicks === 0 && ch === '$') {
      inMathDollar = !inMathDollar;
      current += ch;
      i++;
      continue;
    }

    if (inCodeTicks === 0 && !inMathDollar && ch === '|') {
      cells.push(current.trim());
      current = '';
      i++;
      continue;
    }

    current += ch;
    i++;
  }

  cells.push(current.trim());
  return cells;
}

function parseTableSeparator(line: string): TableAlign[] | null {
  if (!line.includes('|') && !/^\s*:?-{3,}:?\s*$/.test(line)) return null;
  if (!line.includes('|')) return null;
  const cells = splitTableRow(line);
  if (cells.length === 0) return null;
  const aligns: TableAlign[] = [];
  for (const cell of cells) {
    const c = cell.trim();
    if (!/^:?-{1,}:?$/.test(c)) return null;
    if (c.startsWith(':') && c.endsWith(':')) aligns.push('center');
    else if (c.endsWith(':')) aligns.push('right');
    else aligns.push('left');
  }
  return aligns;
}

function measureIndent(prefix: string): number {
  let count = 0;
  for (const ch of prefix) {
    count += ch === '\t' ? 2 : 1;
  }
  return count;
}

const FENCE_OPEN_RE = /^\s*(`{3,}|~{3,})([^\n]*)$/;
const HR_RE = /^\s*([-*_])(?:\s*\1){2,}\s*$/;
const HEADING_RE = /^\s*(#{1,6})\s+(.+?)\s*#*\s*$/;
const QUOTE_RE = /^\s*>\s?/;
const LIST_ITEM_RE = /^([ \t]*)([-*+]|\d+[.)])\s+(.*)$/;
const TASK_PREFIX_RE = /^\[([ xX])\]\s+(.*)$/;
const ALERT_HEADER_RE = /^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$/i;
const DISPLAY_DOLLAR_SINGLE_RE = /^\s*\$\$(.+?)\$\$\s*$/;
const DISPLAY_DOLLAR_OPEN_RE = /^\s*\$\$(.*)$/;
const DISPLAY_BRACKET_SINGLE_RE = /^\s*\\\[(.+?)\\\]\s*$/;
const DISPLAY_BRACKET_OPEN_RE = /^\s*\\\[(.*)$/;

function isBlockStarter(lines: string[], idx: number): boolean {
  const line = lines[idx];
  if (!line.trim()) return true;
  if (FENCE_OPEN_RE.test(line)) return true;
  if (HR_RE.test(line)) return true;
  if (HEADING_RE.test(line)) return true;
  if (QUOTE_RE.test(line)) return true;
  if (LIST_ITEM_RE.test(line)) return true;
  if (DISPLAY_DOLLAR_SINGLE_RE.test(line) || DISPLAY_DOLLAR_OPEN_RE.test(line)) return true;
  if (DISPLAY_BRACKET_SINGLE_RE.test(line) || DISPLAY_BRACKET_OPEN_RE.test(line)) return true;
  if (line.includes('|') && idx + 1 < lines.length && parseTableSeparator(lines[idx + 1]) !== null) {
    return true;
  }
  return false;
}

function tryParseDisplayMath(lines: string[], startIdx: number): { tex: string; nextIdx: number } | null {
  const line = lines[startIdx];

  // Single-line `$$ ... $$`
  const singleDollar = line.match(DISPLAY_DOLLAR_SINGLE_RE);
  if (singleDollar && singleDollar[1].trim()) {
    return { tex: singleDollar[1].trim(), nextIdx: startIdx + 1 };
  }

  // Single-line `\[ ... \]`
  const singleBracket = line.match(DISPLAY_BRACKET_SINGLE_RE);
  if (singleBracket && singleBracket[1].trim()) {
    return { tex: singleBracket[1].trim(), nextIdx: startIdx + 1 };
  }

  // Multi-line `$$ ... $$`
  const openDollar = line.match(DISPLAY_DOLLAR_OPEN_RE);
  if (openDollar) {
    const firstRest = openDollar[1].trim();
    const body: string[] = [];
    if (firstRest) body.push(firstRest);
    let j = startIdx + 1;
    while (j < lines.length) {
      const closeMatch = lines[j].match(/^(.*?)\$\$\s*$/);
      if (closeMatch) {
        if (closeMatch[1].trim()) body.push(closeMatch[1].trimEnd());
        const tex = body.join('\n').trim();
        if (tex) return { tex, nextIdx: j + 1 };
        return null;
      }
      body.push(lines[j]);
      j++;
    }
    // Unclosed `$$`: do not swallow rest of message
    return null;
  }

  // Multi-line `\[ ... \]`
  const openBracket = line.match(DISPLAY_BRACKET_OPEN_RE);
  if (openBracket) {
    const firstRest = openBracket[1].trim();
    const body: string[] = [];
    if (firstRest) body.push(firstRest);
    let j = startIdx + 1;
    while (j < lines.length) {
      const closeMatch = lines[j].match(/^(.*?)\\\]\s*$/);
      if (closeMatch) {
        if (closeMatch[1].trim()) body.push(closeMatch[1].trimEnd());
        const tex = body.join('\n').trim();
        if (tex) return { tex, nextIdx: j + 1 };
        return null;
      }
      body.push(lines[j]);
      j++;
    }
    return null;
  }

  return null;
}

/** Parse Markdown text into structured block elements (with GFM & LaTeX display math). */
export function parseMarkdownBlocks(input: string, depth = 0): MdBlock[] {
  const lines = input.replace(/\r\n/g, '\n').split('\n');
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    // 1. Fenced code block (```+ or ~~~+)
    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const fenceDelim = fenceMatch[1];
      const fenceChar = fenceDelim[0];
      const fenceLen = fenceDelim.length;
      const infoToken = (fenceMatch[2] || '').trim().split(/\s+/)[0] || '';
      const isClosingFence = (candidate: string): boolean => {
        const t = candidate.trim();
        if (t.length < fenceLen) return false;
        for (let k = 0; k < t.length; k++) {
          if (t[k] !== fenceChar) return false;
        }
        return true;
      };
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !isClosingFence(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ type: 'code', lang: infoToken, content: codeLines.join('\n') });
      continue;
    }

    // 2. Display math block (`$$...$$` or `\[...\]`)
    const mathParsed = tryParseDisplayMath(lines, i);
    if (mathParsed) {
      blocks.push({ type: 'math', tex: mathParsed.tex });
      i = mathParsed.nextIdx;
      continue;
    }

    // 3. Horizontal rule (must precede list check for `* * *` / `- - -`)
    if (HR_RE.test(line)) {
      blocks.push({ type: 'hr' });
      i++;
      continue;
    }

    // 4. Headings (`h1`..`h6`)
    const headMatch = line.match(HEADING_RE);
    if (headMatch) {
      blocks.push({ type: 'heading', level: headMatch[1].length, text: headMatch[2].trim() });
      i++;
      continue;
    }

    // 5. Blockquotes & GitHub Alerts (`> [!NOTE]`, etc.)
    if (QUOTE_RE.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length && QUOTE_RE.test(lines[i])) {
        qLines.push(lines[i].replace(QUOTE_RE, ''));
        i++;
      }
      const alertMatch = qLines[0]?.match(ALERT_HEADER_RE);
      if (alertMatch && depth < 4) {
        const kind = alertMatch[1].toUpperCase() as AlertKind;
        const inner = qLines.slice(1).join('\n');
        const innerBlocks = inner.trim() ? parseMarkdownBlocks(inner, depth + 1) : [];
        blocks.push({ type: 'alert', kind, blocks: innerBlocks });
      } else {
        const inner = qLines.join('\n');
        const innerBlocks =
          depth < 4 && inner.trim()
            ? parseMarkdownBlocks(inner, depth + 1)
            : [{ type: 'paragraph' as const, text: inner }];
        blocks.push({ type: 'quote', blocks: innerBlocks });
      }
      continue;
    }

    // 6. GFM Tables
    if (line.includes('|') && i + 1 < lines.length) {
      const alignments = parseTableSeparator(lines[i + 1]);
      if (alignments !== null) {
        const headers = splitTableRow(line);
        const colCount = Math.max(headers.length, alignments.length);
        while (headers.length < colCount) headers.push('');
        while (alignments.length < colCount) alignments.push('left');
        i += 2;
        const rows: string[][] = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
          const cells = splitTableRow(lines[i]);
          const normalized = cells.slice(0, colCount);
          while (normalized.length < colCount) normalized.push('');
          rows.push(normalized);
          i++;
        }
        blocks.push({ type: 'table', headers, alignments, rows });
        continue;
      }
    }

    // 7. Lists (nested bullets, ordered lists, task lists, continuation lines)
    if (LIST_ITEM_RE.test(line)) {
      const items: MdListItem[] = [];
      const indentStack: number[] = [];

      while (i < lines.length) {
        const m = lines[i].match(LIST_ITEM_RE);
        if (m) {
          const rawIndent = measureIndent(m[1]);
          while (indentStack.length > 0 && rawIndent < indentStack[indentStack.length - 1]) {
            indentStack.pop();
          }
          if (indentStack.length === 0 || rawIndent > indentStack[indentStack.length - 1]) {
            indentStack.push(rawIndent);
          }
          const logicalIndent = Math.min(5, Math.max(0, indentStack.length - 1));
          const ordered = /^\d+[.)]$/.test(m[2]);
          const rawBody = m[3].trim();

          let task: 'checked' | 'unchecked' | undefined;
          let text = rawBody;
          if (!ordered) {
            const tm = rawBody.match(TASK_PREFIX_RE);
            if (tm) {
              task = tm[1] === ' ' ? 'unchecked' : 'checked';
              text = tm[2].trim();
            }
          }

          const marker = ordered
            ? m[2].endsWith(')') ? `${m[2].slice(0, -1)}.` : m[2]
            : logicalIndent === 0
              ? '•'
              : logicalIndent === 1
                ? '◦'
                : '▪';

          items.push({ marker, ordered, indent: logicalIndent, task, text });
          i++;
          continue;
        }

        // Indented continuation line belonging to the previous list item
        if (
          items.length > 0 &&
          lines[i].trim() &&
          /^[ \t]{2,}/.test(lines[i]) &&
          !isBlockStarter(lines, i)
        ) {
          items[items.length - 1].text += `\n${lines[i].trim()}`;
          i++;
          continue;
        }

        break;
      }

      blocks.push({ type: 'list', items });
      continue;
    }

    // 8. Paragraph
    const paraLines: string[] = [];
    while (i < lines.length && lines[i].trim()) {
      if (paraLines.length > 0 && isBlockStarter(lines, i)) {
        // Double-check display math starter only stops paragraph if it actually closes
        if (
          (DISPLAY_DOLLAR_OPEN_RE.test(lines[i]) || DISPLAY_BRACKET_OPEN_RE.test(lines[i])) &&
          !DISPLAY_DOLLAR_SINGLE_RE.test(lines[i]) &&
          !DISPLAY_BRACKET_SINGLE_RE.test(lines[i]) &&
          tryParseDisplayMath(lines, i) === null
        ) {
          paraLines.push(lines[i]);
          i++;
          continue;
        }
        break;
      }
      paraLines.push(lines[i]);
      i++;
    }
    if (paraLines.length > 0) {
      blocks.push({ type: 'paragraph', text: paraLines.join('\n') });
    }
  }

  return blocks;
}
