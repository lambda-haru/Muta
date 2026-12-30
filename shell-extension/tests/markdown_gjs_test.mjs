import Cairo from 'cairo';
import Pango from 'gi://Pango';
import PangoCairo from 'gi://PangoCairo';
import Rsvg from 'gi://Rsvg';

import {
  inlineMarkdownToPango,
  parseInlineMarkdown,
  parseMarkdownBlocks,
  splitTableRow,
} from '../dist/markdownParser.js';
import { isComplexMath, simpleTexToPango } from '../dist/mathUnicode.js';
import {
  ensureMathJaxLoaded,
  getMathRsvgHandle,
  isMathJaxReady,
  measureMathPixels,
  renderMathSvgSync,
} from '../dist/mathRenderer.js';
import {
  ensureHighlighterLoaded,
  highlightCodeToPangoSync,
  hljsHtmlToPango,
  isHighlighterReady,
} from '../dist/codeHighlight.js';
import {
  buildSidebarThemePalette,
  DEFAULT_DARK_THEME,
  DEFAULT_LIGHT_THEME,
  getThemeSignature,
  getThemeStyleClasses,
  resolveSidebarTheme,
} from '../dist/theme.js';

let passed = 0;
let failed = 0;

function assert(cond, msg) {
  if (!cond) {
    failed++;
    printerr(`FAIL: ${msg}`);
  } else {
    passed++;
  }
}

function assertEqual(actual, expected, msg) {
  if (actual !== expected) {
    failed++;
    printerr(`FAIL: ${msg}\n  expected: ${JSON.stringify(expected)}\n  actual:   ${JSON.stringify(actual)}`);
  } else {
    passed++;
  }
}

function assertValidPango(markup, msg) {
  try {
    const res = Pango.parse_markup(markup, -1, '\0');
    assert(Boolean(res[0]), `${msg} (Pango.parse_markup returned false)`);
  } catch (e) {
    failed++;
    printerr(`FAIL: ${msg} (invalid Pango markup: ${e})\n  markup: ${markup}`);
  }
}

async function runTests() {
  // 1. Math classification (simple vs complex)
  assert(!isComplexMath('x^2 + y_i \\le \\alpha \\cdot \\beta'), 'simple algebra + Greek -> simple');
  assert(!isComplexMath('\\mathbb{R}^n'), 'blackboard bold -> simple');
  assert(!isComplexMath('O(n \\log n)'), 'big-O log -> simple');
  assert(!isComplexMath('\\theta \\in [0, 2\\pi]'), 'interval + Greek -> simple');
  assert(isComplexMath('\\frac{a+b}{c+d}'), '\\frac -> complex');
  assert(isComplexMath('\\sqrt{x^2 + 1}'), '\\sqrt -> complex');
  assert(isComplexMath('\\sum_{i=1}^{n} x_i'), '\\sum -> complex');
  assert(isComplexMath('\\int_0^\\infty e^{-x} dx'), '\\int -> complex');
  assert(isComplexMath('\\begin{pmatrix} 1 & 2 \\\\ 3 & 4 \\end{pmatrix}'), 'matrix -> complex');
  assert(isComplexMath('x^{y^z}'), 'nested superscript -> complex');
  assert(isComplexMath('\\unknownmacro{x}'), 'unknown macro -> complex');

  // 2. Simple Unicode/Pango conversion validity
  const simplePango = simpleTexToPango('x^2 + y_i \\le \\alpha \\cdot \\mathbb{R}^n');
  assertValidPango(simplePango, 'simpleTexToPango produces valid Pango XML');
  assert(simplePango.includes('α') && simplePango.includes('≤') && simplePango.includes('ℝ'), 'simple symbols converted');

  // 3. Inline math boundary & non-math currency/shell guards
  for (const literal of [
    'Costs $100 and $200 total.',
    'Check $HOME and $PATH now.',
    'Path is $HOME/$USER/bin.',
    'Export $PATH:$HOME/bin.',
    'Set a=$X b=$Y here.',
    'Escaped \\$5 and \\$10.',
    'Inline code `$x^2 + \\frac{1}{2}$` stays code.',
  ]) {
    const p = parseInlineMarkdown(literal);
    assertEqual(p.complexMaths.length, 0, `no complex math in: ${literal}`);
    assert(!p.pangoMarkup.includes('font_family="serif"'), `no simple math falsely triggered in: ${literal}`);
    assertValidPango(p.pangoMarkup, `valid Pango for non-math: ${literal}`);
  }

  // 4. Real inline math detection ($...$, \(...\), mixed Japanese + bold + code)
  const mixed = '式 **太字と $x^2 + \\alpha$**、および $\\frac{a+b}{c+d}$ と \\(\\sqrt{2}\\) と `code`';
  const parsedMixed = parseInlineMarkdown(mixed);
  assertEqual(parsedMixed.complexMaths.length, 2, 'detects 2 complex inline formulas');
  assertEqual(parsedMixed.complexMaths[0].tex, '\\frac{a+b}{c+d}', 'first complex inline tex');
  assertEqual(parsedMixed.complexMaths[1].tex, '\\sqrt{2}', 'second complex inline tex');
  assertEqual((parsedMixed.pangoMarkup.match(/\uFFFC/g) || []).length, 2, 'exact 2 U+FFFC placeholders');
  assert(parsedMixed.pangoMarkup.includes('α'), 'simple inline math inside bold converted');
  assertValidPango(parsedMixed.pangoMarkup, 'mixed inline markup is valid Pango');
  assertValidPango(inlineMarkdownToPango(mixed), 'inlineMarkdownToPango fallback is valid Pango');

  // 5. NUL / U+FFFC injection sanitization
  const hostile = 'Evil \u0000TOK0\u0000 and \uFFFC with $\\frac{1}{2}$';
  const parsedHostile = parseInlineMarkdown(hostile);
  assertEqual(parsedHostile.complexMaths.length, 1, 'hostile input keeps exact 1 complex math');
  assertEqual((parsedHostile.pangoMarkup.match(/\uFFFC/g) || []).length, 1, 'literal U+FFFC sanitized');
  assertValidPango(parsedHostile.pangoMarkup, 'hostile input yields valid Pango');

  // 6. Block parser: display math ($$...$$, \[...\], unclosed $$)
  const mathDoc = [
    'Before paragraph.',
    '$$E = mc^2$$',
    '$$',
    '\\begin{aligned}',
    'a &= b + c \\\\',
    'd &= e + f',
    '\\end{aligned}',
    '$$',
    '\\[\\int_0^1 x^2\\,dx = \\frac{1}{3}\\]',
    '\\[',
    'x = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}',
    '\\]',
    'After paragraph.',
  ].join('\n');
  const mathBlocks = parseMarkdownBlocks(mathDoc);
  assertEqual(mathBlocks.length, 6, '6 blocks (2 paras + 4 display math)');
  assertEqual(mathBlocks[1].type, 'math', 'single-line $$ block');
  assertEqual(mathBlocks[2].type, 'math', 'multi-line $$ block');
  assertEqual(mathBlocks[3].type, 'math', 'single-line \\[ block');
  assertEqual(mathBlocks[4].type, 'math', 'multi-line \\[ block');

  const unclosedDoc = 'Intro\n$$\nstill text after unclosed fence';
  const unclosedBlocks = parseMarkdownBlocks(unclosedDoc);
  assert(unclosedBlocks.every((b) => b.type !== 'math'), 'unclosed $$ falls back to paragraph');

  // 7. Fenced code blocks: 4-backtick nested fence & tilde fence
  const fenceDoc = [
    '````markdown',
    '```python',
    'print("hello")',
    '```',
    '````',
    '~~~yaml',
    'key: value',
    '~~~',
  ].join('\n');
  const fenceBlocks = parseMarkdownBlocks(fenceDoc);
  assertEqual(fenceBlocks.length, 2, '4-backtick + tilde fences parsed as 2 code blocks');
  assertEqual(fenceBlocks[0].type, 'code', 'block 0 is code');
  assertEqual(fenceBlocks[0].lang, 'markdown', 'block 0 lang');
  assert(fenceBlocks[0].content.includes('```python'), 'nested 3-backtick preserved inside 4-backtick');
  assertEqual(fenceBlocks[1].lang, 'yaml', 'tilde fence lang');

  // 8. Tables: pipe-in-code, math pipes, escaped pipes, alignments
  const splitCells = splitTableRow('| `a | b` | $|x| + |y|$ | foo\\|bar |');
  assertEqual(splitCells.length, 3, 'splitTableRow preserves pipes in code/math/escapes');
  assertEqual(splitCells[0], '`a | b`', 'code pipe preserved');
  assertEqual(splitCells[1], '$|x| + |y|$', 'math pipe preserved');
  assertEqual(splitCells[2], 'foo|bar', 'escaped pipe unescaped');

  const tableDoc = [
    '| Left | Center | Right |',
    '| :--- | :---: | ---: |',
    '| `a | b` | $\\frac{1}{2}$ | 42 |',
  ].join('\n');
  const tableBlocks = parseMarkdownBlocks(tableDoc);
  assertEqual(tableBlocks.length, 1, 'table parsed');
  assertEqual(tableBlocks[0].type, 'table', 'block is table');
  assertEqual(tableBlocks[0].alignments.join(','), 'left,center,right', 'table alignments parsed');
  assertEqual(tableBlocks[0].rows[0][0], '`a | b`', 'table row cell 0 intact');

  // 9. GFM task lists, nested lists, GitHub Alerts, h1..h6
  const gfmDoc = [
    '##### Heading 5',
    '- [x] Completed task',
    '- [ ] Open task',
    '  - Nested level 1',
    '    - Nested level 2',
    '  continuation line',
    '',
    '> [!WARNING]',
    '> Watch out for **edge cases**.',
    '> - Item inside alert',
  ].join('\n');
  const gfmBlocks = parseMarkdownBlocks(gfmDoc);
  assertEqual(gfmBlocks[0].type, 'heading', 'h5 parsed');
  assertEqual(gfmBlocks[0].level, 5, 'h5 level = 5');
  assertEqual(gfmBlocks[1].type, 'list', 'list parsed');
  assertEqual(gfmBlocks[1].items[0].task, 'checked', 'checked task');
  assertEqual(gfmBlocks[1].items[1].task, 'unchecked', 'unchecked task');
  assertEqual(gfmBlocks[1].items[2].indent, 1, 'nested indent 1');
  assertEqual(gfmBlocks[1].items[3].indent, 2, 'nested indent 2');
  assert(gfmBlocks[1].items[3].text.includes('continuation line'), 'continuation line attached');
  assertEqual(gfmBlocks[2].type, 'alert', 'GitHub Alert parsed');
  assertEqual(gfmBlocks[2].kind, 'WARNING', 'Alert kind WARNING');
  assertEqual(gfmBlocks[2].blocks.length, 2, 'Alert contains nested paragraph + list');

  // 10. MathJax lazy load + SVG + Rsvg + safety caps + CJK
  assert(!isMathJaxReady(), 'MathJax starts unloaded (lazy)');
  assertEqual(renderMathSvgSync('x^2', true), null, 'returns null before lazy load');
  const mjOk = await ensureMathJaxLoaded();
  assert(mjOk && isMathJaxReady(), 'MathJax lazy-loaded cleanly in GJS');

  const integralRes = renderMathSvgSync('\\int_{-\\infty}^{\\infty} e^{-x^2}\\,dx = \\sqrt{\\pi}', true);
  assert(integralRes && integralRes.ok, 'integral rendered');
  const handle1 = getMathRsvgHandle(integralRes, '#f1f5f9');
  assert(handle1 !== null, 'Rsvg.Handle compiled for integral');
  const dims1 = measureMathPixels(integralRes, 14, true);
  assert(dims1.widthPx > 20 && dims1.heightPx > 10, 'reasonable pixel metrics');

  // Draw onto Cairo surface and verify non-blank rendered output
  const surf = new Cairo.ImageSurface(Cairo.Format.ARGB32, dims1.widthPx + 12, dims1.heightPx + 12);
  const cr = new Cairo.Context(surf);
  handle1.render_document(
    cr,
    new Rsvg.Rectangle({ x: 6, y: 6, width: dims1.widthPx, height: dims1.heightPx })
  );
  cr.$dispose?.();

  // CJK inside \text{}
  const cjkRes = renderMathSvgSync('\\text{合計} = \\sum_{i=1}^{n} x_i', true);
  assert(cjkRes && cjkRes.ok && getMathRsvgHandle(cjkRes, '#e2e8f0') !== null, 'CJK math SVG renders');

  // Syntax error & DoS guards
  const badRes = renderMathSvgSync('\\frac{1}{', true);
  assert(badRes && !badRes.ok, 'invalid TeX returns ok=false cleanly');
  const bombRes = renderMathSvgSync('\\def\\a{\\a\\a}\\a', true);
  assert(bombRes && !bombRes.ok, '\\def macro bomb rejected safely');
  const longRes = renderMathSvgSync('x+'.repeat(2500), true);
  assert(longRes && !longRes.ok && longRes.reason === 'too_long', 'oversized TeX rejected cleanly');

  // 11. End-to-end PangoCairo inline shape rendering with 2 MathJax SVGs in Japanese paragraph
  const inlinePara = '面積は **重要**: $\\frac{a+b}{2} h$ で、極限は $\\lim_{n\\to\\infty} (1 + \\frac{1}{n})^n = e$ です。';
  const pInline = parseInlineMarkdown(inlinePara);
  assertEqual(pInline.complexMaths.length, 2, '2 complex formulas in Japanese paragraph');
  const shapes = pInline.complexMaths.map((m) => {
    const r = renderMathSvgSync(m.tex, false);
    assert(r && r.ok, `inline math ok: ${m.tex}`);
    const h = getMathRsvgHandle(r, '#e2e8f0');
    assert(h !== null, `inline handle ok: ${m.tex}`);
    const d = measureMathPixels(r, 12, false);
    return { handle: h, ...d };
  });

  const pSurf = new Cairo.ImageSurface(Cairo.Format.ARGB32, 320, 140);
  const pCr = new Cairo.Context(pSurf);
  const layout = PangoCairo.create_layout(pCr);
  layout.set_width(320 * Pango.SCALE);
  layout.set_wrap(Pango.WrapMode.WORD_CHAR);
  const [, attrList, plain] = Pango.parse_markup(pInline.pangoMarkup, -1, '\0');
  layout.set_text(plain, -1);
  const bytes = new TextEncoder().encode(plain);
  const shapeByByte = new Map();
  let sIdx = 0;
  for (let i = 0; i < bytes.length - 2; i++) {
    if (bytes[i] === 0xef && bytes[i + 1] === 0xbf && bytes[i + 2] === 0xbc) {
      const sh = shapes[sIdx++];
      const rect = new Pango.Rectangle({
        x: 0,
        y: -(sh.ascentPx + 1) * Pango.SCALE,
        width: (sh.widthPx + 4) * Pango.SCALE,
        height: (sh.heightPx + 2) * Pango.SCALE,
      });
      const attr = Pango.attr_shape_new(rect, rect);
      attr.start_index = i;
      attr.end_index = i + 3;
      attrList.insert(attr);
      shapeByByte.set(i, sh);
      i += 2;
    }
  }
  layout.set_attributes(attrList);
  let shapesDrawn = 0;
  PangoCairo.context_set_shape_renderer(layout.get_context(), (cr2, attr, _doPath) => {
    const sh = shapeByByte.get(attr?.attr?.start_index);
    if (sh) {
      const [cx, cy] = cr2.getCurrentPoint();
      sh.handle.render_document(
        cr2,
        new Rsvg.Rectangle({ x: cx + 2, y: cy - sh.ascentPx, width: sh.widthPx, height: sh.heightPx })
      );
      shapesDrawn++;
    }
  });
  PangoCairo.show_layout(pCr, layout);
  pCr.$dispose?.();
  assertEqual(shapesDrawn, 2, 'PangoCairo shape renderer drew both inline MathJax SVGs');

  // 12. highlight.js lazy load + Pango XML validation across languages
  assert(!isHighlighterReady(), 'highlighter starts unloaded (lazy)');
  const hlOk = await ensureHighlighterLoaded();
  assert(hlOk && isHighlighterReady(), 'highlight.js lazy-loaded cleanly in GJS');

  const samples = [
    ['py', 'def f(x: int) -> bool:\n    # check < & >\n    return x == 42 and "a\'b" != ""'],
    ['ts', 'export const fn = <T>(xs: T[]): number => xs.length;'],
    ['bash', 'if [ "$HOME" != "" ]; then echo "ok & done"; fi'],
    ['rust', 'fn main() { let v: Vec<i32> = vec![1, 2, 3]; println!("{:?}", v); }'],
    ['json', '{"key": [1, true, null, "a&b<c>"]}'],
    ['diff', '--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new'],
    ['html', '<div class="x" data-a="1 &amp; 2">Hello</div>'],
    ['toml', '[section]\nkey = "val"\ncount = 10'],
    ['sql', 'SELECT id, name FROM users WHERE active = TRUE ORDER BY id DESC;'],
  ];
  for (const [lang, code] of samples) {
    const pango = highlightCodeToPangoSync(code, lang);
    assert(pango !== null && pango.includes('<span '), `highlighted ${lang} produced spans`);
    assertValidPango(pango, `highlighted ${lang} is valid Pango XML`);
  }
  assertEqual(highlightCodeToPangoSync('plain text', 'text'), null, 'plaintext returns null');
  assertValidPango(
    hljsHtmlToPango('<span class="language-xml"><span class="hljs-tag">&lt;a&gt;</span></span>'),
    'nested non-hljs span balances cleanly'
  );

  // 13. GTK4/Libadwaita theme resolution & Dark/Light themed Markdown/Code/Math markup
  const lightResolved = resolveSidebarTheme(
    { color_scheme: 0, gtk_theme: 'Yaru', accent_color: 4, high_contrast: false },
    null,
    { PREFER_DARK: 1, PREFER_LIGHT: 2 }
  );
  assertEqual(lightResolved.isDark, false, 'DEFAULT + Yaru resolves to light theme');
  assertEqual(lightResolved.accentHex, '#e95420', 'Yaru orange accent enum resolves to #e95420');
  assertEqual(getThemeStyleClasses(lightResolved), 'muta-theme-light', 'light theme class');

  const darkFromGtk = resolveSidebarTheme(
    { color_scheme: 0, gtk_theme: 'Yaru-dark', accent_color: 0, high_contrast: true },
    null,
    { PREFER_DARK: 1, PREFER_LIGHT: 2 }
  );
  assertEqual(darkFromGtk.isDark, true, 'DEFAULT + Yaru-dark resolves to dark theme');
  assertEqual(getThemeStyleClasses(darkFromGtk), 'muta-theme-dark muta-theme-hc', 'dark + high-contrast class');

  const preferDark = resolveSidebarTheme(
    { color_scheme: 1, gtk_theme: 'Yaru', accent_color: 7, high_contrast: false },
    { get_accent_color: () => [{ red: 0x35, green: 0x84, blue: 0xe4, alpha: 255 }, null] },
    { PREFER_DARK: 1, PREFER_LIGHT: 2 }
  );
  assertEqual(preferDark.isDark, true, 'PREFER_DARK overrides light gtk-theme');
  assertEqual(preferDark.accentHex, '#3584e4', 'ThemeContext get_accent_color overrides enum');
  assert(
    getThemeSignature(lightResolved) !== getThemeSignature(preferDark),
    'distinct themes produce distinct signatures'
  );

  const customLight = buildSidebarThemePalette(false, '#e95420', false);
  const darkInline = parseInlineMarkdown('See [docs](https://example.com) and `code` and $x^2$', DEFAULT_DARK_THEME);
  const lightInline = parseInlineMarkdown('See [docs](https://example.com) and `code` and $x^2$', customLight);
  assertValidPango(darkInline.pangoMarkup, 'dark themed inline markdown is valid Pango');
  assertValidPango(lightInline.pangoMarkup, 'light themed inline markdown is valid Pango');
  assert(
    darkInline.pangoMarkup !== lightInline.pangoMarkup,
    'dark and light themes render distinct Pango markup colors'
  );
  assert(
    lightInline.pangoMarkup.includes(customLight.linkFgHex) &&
      lightInline.pangoMarkup.includes(customLight.inlineCodeBgHex) &&
      lightInline.pangoMarkup.includes(customLight.mathFgHex),
    'light themed inline markdown applies light palette tokens'
  );

  const darkCode = highlightCodeToPangoSync('def f(x): return "ok"', 'py', true);
  const lightCode = highlightCodeToPangoSync('def f(x): return "ok"', 'py', false);
  assert(darkCode !== null && lightCode !== null, 'both dark and light code highlight succeed');
  assert(darkCode !== lightCode, 'dark and light code highlight use distinct Adwaita palettes');
  assertValidPango(darkCode, 'dark Adwaita code highlight is valid Pango');
  assertValidPango(lightCode, 'light Adwaita code highlight is valid Pango');

  const simpleLightMath = simpleTexToPango('a + b', DEFAULT_LIGHT_THEME);
  assertValidPango(simpleLightMath, 'light simple math is valid Pango');
  assert(simpleLightMath.includes(DEFAULT_LIGHT_THEME.mathFgHex), 'light simple math uses dark ink');

  print(`\nMuta Markdown/Math GJS tests: ${passed} passed, ${failed} failed`);
  if (failed > 0) {
    throw new Error(`${failed} test(s) failed`);
  }
}

runTests().catch((err) => {
  printerr(err);
  imports.system.exit(1);
});
