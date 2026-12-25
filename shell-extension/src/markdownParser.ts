export type MdBlock =
  | { type: 'heading'; level: number; text: string }
  | { type: 'code'; lang: string; content: string }
  | { type: 'list'; items: Array<{ marker: string; text: string }> }
  | { type: 'quote'; lines: string[] }
  | { type: 'table'; headers: string[]; rows: string[][] }
  | { type: 'hr' }
  | { type: 'paragraph'; text: string };

/** Escape XML special characters for safe Pango markup. */
export function escapePango(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/** Convert inline Markdown (`code`, **bold**, *italic*, ~~strike~~, [label](url)) to Pango markup. */
export function inlineMarkdownToPango(raw: string): string {
  // 1. Protect inline code spans first so markdown syntax inside backticks is never parsed
  const codeSpans: string[] = [];
  let text = raw.replace(/`([^`\n]+)`/g, (_m, code: string) => {
    const idx = codeSpans.length;
    codeSpans.push(
      `<tt><span background="#1e293b" foreground="#7dd3fc">\u2009${escapePango(code)}\u2009</span></tt>`
    );
    return `\u0000CODE${idx}\u0000`;
  });

  // 2. Escape remaining plain text for XML/Pango safety
  text = escapePango(text);

  // 3. Links: [label](url)
  text = text.replace(
    /\[([^\]]+)\]\(([^)\s]+)\)/g,
    '<span foreground="#60a5fa" underline="single">$1</span>'
  );

  // 4. Bold + Italic: ***text***
  text = text.replace(/\*\*\*([^*\n]+)\*\*\*/g, '<b><i>$1</i></b>');

  // 5. Bold: **text** or __text__
  text = text.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
  text = text.replace(/(^|[\s(])__([^_\n]+)__(?=$|[\s).,!?])/g, '$1<b>$2</b>');

  // 6. Italic: *text*
  text = text.replace(/(^|[^\w*])\*([^*\n]+)\*(?!\*)/g, '$1<i>$2</i>');

  // 7. Strikethrough: ~~text~~
  text = text.replace(/~~([^~\n]+)~~/g, '<s>$1</s>');

  // 8. Restore inline code spans
  text = text.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx: string) => codeSpans[Number(idx)] ?? '');

  return text;
}

function splitTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, '').replace(/\|$/, '');
  return trimmed.split('|').map((c) => c.trim());
}

function isTableSeparator(line: string): boolean {
  return /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
}

/** Parse Markdown text into structured block elements. */
export function parseMarkdownBlocks(input: string): MdBlock[] {
  const lines = input.replace(/\r\n/g, '\n').split('\n');
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    const fenceMatch = line.match(/^\s*```([a-zA-Z0-9_+-]*)\s*$/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || '';
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ type: 'code', lang, content: codeLines.join('\n') });
      continue;
    }

    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) {
      blocks.push({ type: 'hr' });
      i++;
      continue;
    }

    const headMatch = line.match(/^\s*(#{1,4})\s+(.+)$/);
    if (headMatch) {
      blocks.push({ type: 'heading', level: headMatch[1].length, text: headMatch[2].trim() });
      i++;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      blocks.push({ type: 'quote', lines: qLines });
      continue;
    }

    if (line.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      blocks.push({ type: 'table', headers, rows });
      continue;
    }

    const listMatch = line.match(/^\s*([-*+]|\d+\.)\s+(.+)$/);
    if (listMatch) {
      const items: Array<{ marker: string; text: string }> = [];
      while (i < lines.length) {
        const m = lines[i].match(/^\s*([-*+]|\d+\.)\s+(.+)$/);
        if (!m) break;
        const marker = /^\d+\.$/.test(m[1]) ? m[1] : '•';
        items.push({ marker, text: m[2].trim() });
        i++;
      }
      blocks.push({ type: 'list', items });
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\s*```/.test(lines[i]) &&
      !/^\s*#{1,4}\s+/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*([-*_])\1{2,}\s*$/.test(lines[i]) &&
      !/^\s*([-*+]|\d+\.)\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      paraLines.push(lines[i]);
      i++;
    }
    if (paraLines.length > 0) {
      blocks.push({ type: 'paragraph', text: paraLines.join('\n') });
    }
  }

  return blocks;
}
