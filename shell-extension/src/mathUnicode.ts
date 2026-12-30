/**
 * Lightweight pure-TS LaTeX math classifier & Unicode/Pango renderer.
 *
 * Simple inline math (variables, Greek letters, standard operators, single-level
 * superscripts/subscripts, sets like \mathbb{R}) renders inline inside `St.Label`
 * with zero Cairo/SVG overhead. Any 2D construct (\frac, \sqrt, \sum, \int,
 * matrices, accents, nested scripts, or unknown macros) is classified as complex
 * and routed to MathJax SVG + librsvg.
 */

import { DEFAULT_DARK_THEME, type SidebarThemePalette } from './theme.js';

export function escapePangoXml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

const SIMPLE_SYMBOLS: Record<string, string> = {
  // Lowercase Greek
  alpha: 'α',
  beta: 'β',
  gamma: 'γ',
  delta: 'δ',
  epsilon: 'ϵ',
  varepsilon: 'ε',
  zeta: 'ζ',
  eta: 'η',
  theta: 'θ',
  vartheta: 'ϑ',
  iota: 'ι',
  kappa: 'κ',
  lambda: 'λ',
  mu: 'μ',
  nu: 'ν',
  xi: 'ξ',
  pi: 'π',
  varpi: 'ϖ',
  rho: 'ρ',
  varrho: 'ϱ',
  sigma: 'σ',
  varsigma: 'ς',
  tau: 'τ',
  upsilon: 'υ',
  phi: 'ϕ',
  varphi: 'φ',
  chi: 'χ',
  psi: 'ψ',
  omega: 'ω',
  // Uppercase Greek
  Gamma: 'Γ',
  Delta: 'Δ',
  Theta: 'Θ',
  Lambda: 'Λ',
  Xi: 'Ξ',
  Pi: 'Π',
  Sigma: 'Σ',
  Upsilon: 'Υ',
  Phi: 'Φ',
  Psi: 'Ψ',
  Omega: 'Ω',
  // Relations & operators
  le: '≤',
  leq: '≤',
  ge: '≥',
  geq: '≥',
  ne: '≠',
  neq: '≠',
  approx: '≈',
  equiv: '≡',
  sim: '∼',
  simeq: '≃',
  cong: '≅',
  propto: '∝',
  ll: '≪',
  gg: '≫',
  times: '×',
  cdot: '·',
  cdots: '⋯',
  ldots: '…',
  dots: '…',
  pm: '±',
  mp: '∓',
  div: '÷',
  ast: '∗',
  star: '⋆',
  circ: '∘',
  bullet: '•',
  oplus: '⊕',
  otimes: '⊗',
  odot: '⊙',
  dagger: '†',
  ddagger: '‡',
  // Sets & logic
  in: '∈',
  notin: '∉',
  ni: '∋',
  subset: '⊂',
  subseteq: '⊆',
  supset: '⊃',
  supseteq: '⊇',
  cup: '∪',
  cap: '∩',
  setminus: '∖',
  emptyset: '∅',
  varnothing: '∅',
  forall: '∀',
  exists: '∃',
  nexists: '∄',
  neg: '¬',
  lnot: '¬',
  land: '∧',
  wedge: '∧',
  lor: '∨',
  vee: '∨',
  top: '⊤',
  bot: '⊥',
  perp: '⊥',
  parallel: '∥',
  vdash: '⊢',
  models: '⊨',
  therefore: '∴',
  because: '∵',
  // Arrows
  to: '→',
  rightarrow: '→',
  leftarrow: '←',
  leftrightarrow: '↔',
  Rightarrow: '⇒',
  Leftarrow: '⇐',
  Leftrightarrow: '⇔',
  implies: '⇒',
  iff: '⇔',
  mapsto: '↦',
  uparrow: '↑',
  downarrow: '↓',
  nearrow: '↗',
  searrow: '↘',
  // Misc math symbols
  infty: '∞',
  partial: '∂',
  nabla: '∇',
  ell: 'ℓ',
  hbar: 'ℏ',
  Re: 'ℜ',
  Im: 'ℑ',
  wp: '℘',
  aleph: 'ℵ',
  angle: '∠',
  triangle: '△',
  degree: '°',
  prime: '′',
  mid: '∣',
  nmid: '∤',
  colon: ':',
  // Escaped delimiters / spaces
  '{': '{',
  '}': '}',
  '|': '‖',
  '%': '%',
  '#': '#',
  '&': '&',
  _: '_',
  ',': '\u2009',
  ';': '\u2005',
  ':': '\u2005',
  '!': '',
  ' ': ' ',
  quad: '\u2001',
  qquad: '\u2001\u2001',
  langle: '⟨',
  rangle: '⟩',
  lfloor: '⌊',
  rfloor: '⌋',
  lceil: '⌈',
  rceil: '⌉',
};

const UPRIGHT_FUNCTIONS = new Set([
  'sin', 'cos', 'tan', 'cot', 'sec', 'csc',
  'arcsin', 'arccos', 'arctan', 'sinh', 'cosh', 'tanh',
  'log', 'ln', 'exp', 'det', 'dim', 'ker', 'hom', 'deg',
  'gcd', 'lcm', 'mod', 'bmod', 'Pr', 'arg', 'min', 'max', 'sup', 'inf',
]);

const BLACKBOARD_BOLD: Record<string, string> = {
  A: '𝔸', B: '𝔹', C: 'ℂ', D: '𝔻', E: '𝔼', F: '𝔽', G: '𝔾',
  H: 'ℍ', I: '𝕀', J: '𝕁', K: '𝕂', L: '𝕃', M: '𝕄', N: 'ℕ',
  O: '𝕆', P: 'ℙ', Q: 'ℚ', R: 'ℝ', S: '𝕊', T: '𝕋', U: '𝕌',
  V: '𝕍', W: '𝕎', X: '𝕏', Y: 'ℝ', Z: 'ℤ',
  '0': '𝟘', '1': '𝟙',
};
BLACKBOARD_BOLD.Y = '𝕐';

const SCRIPT_CAL: Record<string, string> = {
  A: '𝒜', B: 'ℬ', C: '𝒞', D: '𝒟', E: 'ℰ', F: 'ℱ', G: '𝒢',
  H: 'ℋ', I: 'ℐ', J: '𝒥', K: '𝒦', L: 'ℒ', M: 'ℳ', N: '𝒩',
  O: '𝒪', P: '𝒫', Q: '𝒬', R: 'ℛ', S: '𝒮', T: '𝒯', U: '𝒰',
  V: '𝒱', W: '𝒲', X: '𝒳', Y: '𝒴', Z: '𝒵',
};

const STYLE_COMMANDS = new Set([
  'mathbb', 'mathcal', 'mathbf', 'mathrm', 'mathit', 'mathsf', 'mathtt',
  'text', 'textrm', 'textbf', 'textit', 'operatorname', 'boldsymbol', 'bm',
]);

/** Commands that always require 2D SVG typesetting via MathJax. */
const COMPLEX_COMMANDS = new Set([
  'frac', 'dfrac', 'tfrac', 'cfrac', 'binom', 'dbinom', 'tbinom', 'over', 'choose',
  'sqrt', 'root',
  'sum', 'prod', 'coprod', 'int', 'iint', 'iiint', 'iiiint', 'oint', 'idotsint',
  'bigcup', 'bigcap', 'bigoplus', 'bigotimes', 'bigsqcup', 'bigvee', 'bigwedge',
  'lim', 'limsup', 'liminf',
  'begin', 'end',
  'left', 'right', 'middle', 'big', 'Big', 'bigg', 'Bigg', 'bigl', 'bigr', 'Bigl', 'Bigr',
  'overset', 'underset', 'stackrel', 'overline', 'underline', 'overbrace', 'underbrace',
  'widehat', 'widetilde', 'overrightarrow', 'overleftarrow', 'overleftrightarrow',
  'vec', 'hat', 'bar', 'tilde', 'check', 'acute', 'grave', 'breve', 'dot', 'ddot',
  'cancel', 'bcancel', 'xcancel', 'boxed', 'color', 'textcolor', 'colorbox', 'bbox',
  'xrightarrow', 'xleftarrow', 'xRightarrow', 'xLeftarrow', 'xleftrightarrow',
  'pmod', 'substack', 'genfrac', 'phantom', 'hphantom', 'vphantom', 'not',
  'ce', 'pu', 'bra', 'ket', 'braket', 'dv', 'pdv', 'eval',
]);

function readBraceGroup(src: string, start: number): { content: string; end: number } | null {
  if (src[start] !== '{') return null;
  let depth = 0;
  let i = start;
  while (i < src.length) {
    const ch = src[i];
    if (ch === '\\') {
      i += 2;
      continue;
    }
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) {
        return { content: src.slice(start + 1, i), end: i + 1 };
      }
    }
    i++;
  }
  return null;
}

/**
 * Determine whether an inline TeX expression needs full MathJax SVG typesetting.
 * Any 2D construct, nested script, line break, alignment tab, or unrecognized macro
 * returns `true`.
 */
export function isComplexMath(tex: string): boolean {
  const s = tex.trim();
  if (!s) return false;
  if (s.includes('\n')) return true;

  let i = 0;
  let braceDepth = 0;
  while (i < s.length) {
    const ch = s[i];
    if (ch === '\\') {
      const next = s[i + 1];
      if (next === undefined) return true;
      if (next === '\\') return true; // line break \\
      if (/[a-zA-Z]/.test(next)) {
        let j = i + 1;
        while (j < s.length && /[a-zA-Z]/.test(s[j])) j++;
        const cmd = s.slice(i + 1, j);
        if (COMPLEX_COMMANDS.has(cmd)) return true;
        if (cmd === 'min' || cmd === 'max' || cmd === 'sup' || cmd === 'inf' || cmd === 'arg') {
          // If followed by subscript/superscript (e.g. \max_{x \in S}), render with MathJax
          let k = j;
          while (k < s.length && s[k] === ' ') k++;
          if (s[k] === '_' || s[k] === '^') return true;
        }
        if (
          !Object.prototype.hasOwnProperty.call(SIMPLE_SYMBOLS, cmd) &&
          !UPRIGHT_FUNCTIONS.has(cmd) &&
          !STYLE_COMMANDS.has(cmd)
        ) {
          return true;
        }
        // Check style command argument validity
        if (STYLE_COMMANDS.has(cmd)) {
          let k = j;
          while (k < s.length && s[k] === ' ') k++;
          const grp = readBraceGroup(s, k);
          if (!grp) return true;
          if (cmd === 'mathbb') {
            for (const c of grp.content.trim()) {
              if (!BLACKBOARD_BOLD[c]) return true;
            }
          } else if (cmd === 'mathcal') {
            for (const c of grp.content.trim()) {
              if (!SCRIPT_CAL[c]) return true;
            }
          }
          // Non-text style commands with nested commands may need MathJax
          if (cmd !== 'text' && cmd !== 'textrm' && cmd !== 'textbf' && cmd !== 'textit' && cmd !== 'operatorname') {
            if (grp.content.includes('\\') || grp.content.includes('^') || grp.content.includes('_')) {
              return true;
            }
          }
          i = grp.end;
          continue;
        }
        i = j;
        continue;
      } else {
        if (!Object.prototype.hasOwnProperty.call(SIMPLE_SYMBOLS, next)) {
          return true;
        }
        i += 2;
        continue;
      }
    }

    if (ch === '&') return true;

    if (ch === '^' || ch === '_') {
      let k = i + 1;
      while (k < s.length && s[k] === ' ') k++;
      if (k >= s.length) return true;
      if (s[k] === '{') {
        const grp = readBraceGroup(s, k);
        if (!grp) return true;
        // Nested script inside script -> MathJax
        if (grp.content.includes('^') || grp.content.includes('_')) return true;
        if (isComplexMath(grp.content)) return true;
        i = grp.end;
        // Simultaneous sub+sup on same base like x_i^2 is fine if both are short,
        // otherwise route long stacked sub/sup to MathJax
        continue;
      } else if (s[k] === '\\') {
        let j = k + 1;
        while (j < s.length && /[a-zA-Z]/.test(s[j])) j++;
        const cmd = s.slice(k + 1, j);
        if (!Object.prototype.hasOwnProperty.call(SIMPLE_SYMBOLS, cmd)) return true;
        i = j;
        continue;
      } else {
        i = k + 1;
        continue;
      }
    }

    if (ch === '{') {
      braceDepth++;
      i++;
      continue;
    }
    if (ch === '}') {
      braceDepth--;
      if (braceDepth < 0) return true;
      i++;
      continue;
    }

    i++;
  }

  return braceDepth !== 0;
}

function renderSimpleInner(src: string, inScript: boolean): string {
  let out = '';
  let i = 0;

  while (i < src.length) {
    const ch = src[i];

    if (ch === ' ' || ch === '\t') {
      // Collapse runs of spaces to a single space
      while (i < src.length && (src[i] === ' ' || src[i] === '\t')) i++;
      if (out.length > 0 && !out.endsWith(' ')) out += ' ';
      continue;
    }

    if (ch === '\\') {
      const next = src[i + 1];
      if (next === undefined) break;
      if (/[a-zA-Z]/.test(next)) {
        let j = i + 1;
        while (j < src.length && /[a-zA-Z]/.test(src[j])) j++;
        const cmd = src.slice(i + 1, j);
        i = j;

        if (STYLE_COMMANDS.has(cmd)) {
          while (i < src.length && src[i] === ' ') i++;
          const grp = readBraceGroup(src, i);
          if (grp) {
            i = grp.end;
            const inner = grp.content;
            if (cmd === 'mathbb') {
              const mapped = Array.from(inner.trim())
                .map((c) => BLACKBOARD_BOLD[c] ?? c)
                .join('');
              out += escapePangoXml(mapped);
            } else if (cmd === 'mathcal') {
              const mapped = Array.from(inner.trim())
                .map((c) => SCRIPT_CAL[c] ?? c)
                .join('');
              out += escapePangoXml(mapped);
            } else if (cmd === 'mathbf' || cmd === 'textbf' || cmd === 'boldsymbol' || cmd === 'bm') {
              out += `<b>${escapePangoXml(inner)}</b>`;
            } else if (cmd === 'mathtt') {
              out += `<tt>${escapePangoXml(inner)}</tt>`;
            } else if (cmd === 'mathit' || cmd === 'textit') {
              out += `<i>${escapePangoXml(inner)}</i>`;
            } else {
              // \text, \textrm, \mathrm, \mathsf, \operatorname
              out += escapePangoXml(inner);
            }
            continue;
          }
        }

        if (UPRIGHT_FUNCTIONS.has(cmd)) {
          out += escapePangoXml(cmd);
          continue;
        }

        if (Object.prototype.hasOwnProperty.call(SIMPLE_SYMBOLS, cmd)) {
          out += escapePangoXml(SIMPLE_SYMBOLS[cmd]);
          continue;
        }

        out += escapePangoXml(`\\${cmd}`);
        continue;
      } else {
        i += 2;
        if (Object.prototype.hasOwnProperty.call(SIMPLE_SYMBOLS, next)) {
          out += escapePangoXml(SIMPLE_SYMBOLS[next]);
        } else {
          out += escapePangoXml(next);
        }
        continue;
      }
    }

    if ((ch === '^' || ch === '_') && !inScript) {
      const tag = ch === '^' ? 'sup' : 'sub';
      i++;
      while (i < src.length && src[i] === ' ') i++;
      if (i >= src.length) break;
      let innerHtml = '';
      if (src[i] === '{') {
        const grp = readBraceGroup(src, i);
        if (grp) {
          innerHtml = renderSimpleInner(grp.content, true);
          i = grp.end;
        }
      } else if (src[i] === '\\') {
        let j = i + 1;
        while (j < src.length && /[a-zA-Z]/.test(src[j])) j++;
        if (j === i + 1 && j < src.length) j++;
        innerHtml = renderSimpleInner(src.slice(i, j), true);
        i = j;
      } else {
        innerHtml = renderSimpleInner(src[i], true);
        i++;
      }
      out += `<${tag}>${innerHtml}</${tag}>`;
      continue;
    }

    if (ch === '{') {
      const grp = readBraceGroup(src, i);
      if (grp) {
        out += renderSimpleInner(grp.content, inScript);
        i = grp.end;
        continue;
      }
      i++;
      continue;
    }
    if (ch === '}') {
      i++;
      continue;
    }

    // ASCII Latin variable letters -> italic (standard TeX math convention)
    if (/[a-zA-Z]/.test(ch)) {
      let j = i;
      while (j < src.length && /[a-zA-Z]/.test(src[j])) j++;
      const run = src.slice(i, j);
      out += `<i>${escapePangoXml(run)}</i>`;
      i = j;
      continue;
    }

    // Pretty minus sign (U+2212) instead of hyphen-minus
    if (ch === '-') {
      out += '−';
      i++;
      continue;
    }

    // Pretty apostrophe prime
    if (ch === "'") {
      out += '′';
      i++;
      continue;
    }

    out += escapePangoXml(ch);
    i++;
  }

  return out.trim();
}

/** Convert simple inline TeX math to clean Pango markup (no MathJax required). */
export function simpleTexToPango(tex: string, theme: SidebarThemePalette = DEFAULT_DARK_THEME): string {
  const rendered = renderSimpleInner(tex.trim(), false);
  return `<span font_family="serif" foreground="${theme.mathFgHex}">${rendered}</span>`;
}

/** Monospace raw-TeX fallback markup (used on parse error or while MathJax lazy-loads). */
export function texToFallbackPango(tex: string, theme: SidebarThemePalette = DEFAULT_DARK_THEME): string {
  return `<tt><span background="${theme.mathFallbackBgHex}" foreground="${theme.fgHex}">\u2009${escapePangoXml(tex.trim())}\u2009</span></tt>`;
}
