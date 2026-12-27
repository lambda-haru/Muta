import { mathjax } from 'mathjax-full/js/mathjax.js';
import { TeX } from 'mathjax-full/js/input/tex.js';
import { SVG } from 'mathjax-full/js/output/svg.js';
import { liteAdaptor } from 'mathjax-full/js/adaptors/liteAdaptor.js';
import { RegisterHTMLHandler } from 'mathjax-full/js/handlers/html.js';

// Explicitly register safe math TeX packages (exclude html, action, setoptions, newcommand, noerrors)
import 'mathjax-full/js/input/tex/base/BaseConfiguration.js';
import 'mathjax-full/js/input/tex/ams/AmsConfiguration.js';
import 'mathjax-full/js/input/tex/amscd/AmsCdConfiguration.js';
import 'mathjax-full/js/input/tex/bbox/BboxConfiguration.js';
import 'mathjax-full/js/input/tex/boldsymbol/BoldsymbolConfiguration.js';
import 'mathjax-full/js/input/tex/braket/BraketConfiguration.js';
import 'mathjax-full/js/input/tex/cancel/CancelConfiguration.js';
import 'mathjax-full/js/input/tex/cases/CasesConfiguration.js';
import 'mathjax-full/js/input/tex/centernot/CenternotConfiguration.js';
import 'mathjax-full/js/input/tex/color/ColorConfiguration.js';
import 'mathjax-full/js/input/tex/empheq/EmpheqConfiguration.js';
import 'mathjax-full/js/input/tex/enclose/EncloseConfiguration.js';
import 'mathjax-full/js/input/tex/extpfeil/ExtpfeilConfiguration.js';
import 'mathjax-full/js/input/tex/gensymb/GensymbConfiguration.js';
import 'mathjax-full/js/input/tex/mathtools/MathtoolsConfiguration.js';
import 'mathjax-full/js/input/tex/mhchem/MhchemConfiguration.js';
import 'mathjax-full/js/input/tex/noundefined/NoUndefinedConfiguration.js';
import 'mathjax-full/js/input/tex/physics/PhysicsConfiguration.js';
import 'mathjax-full/js/input/tex/textcomp/TextcompConfiguration.js';
import 'mathjax-full/js/input/tex/textmacros/TextMacrosConfiguration.js';
import 'mathjax-full/js/input/tex/unicode/UnicodeConfiguration.js';
import 'mathjax-full/js/input/tex/upgreek/UpgreekConfiguration.js';
import 'mathjax-full/js/input/tex/verb/VerbConfiguration.js';

const PACKAGES = [
  'base',
  'ams',
  'amscd',
  'bbox',
  'boldsymbol',
  'braket',
  'cancel',
  'cases',
  'centernot',
  'color',
  'empheq',
  'enclose',
  'extpfeil',
  'gensymb',
  'mathtools',
  'mhchem',
  'noundefined',
  'physics',
  'textcomp',
  'textmacros',
  'unicode',
  'upgreek',
  'verb',
];

const adaptor = liteAdaptor();
RegisterHTMLHandler(adaptor);

const texInput = new TeX({
  packages: PACKAGES,
  maxMacros: 1000,
  maxBuffer: 5 * 1024,
  noundefined: {
    color: '#fbbf24',
  },
  formatError(_jax, err) {
    throw err;
  },
});

const svgOutput = new SVG({
  fontCache: 'local',
  exFactor: 0.5,
  mtextInheritFont: true,
});

const htmlDoc = mathjax.document('', {
  InputJax: texInput,
  OutputJax: svgOutput,
});

function parseEx(str) {
  if (!str) return 0;
  const m = String(str).match(/(-?\d+(?:\.\d+)?)ex/);
  return m ? Number(m[1]) : 0;
}

/**
 * Render TeX math to a self-contained SVG string with typographic metrics.
 * Throws on TeX syntax errors so the caller can fall back cleanly.
 */
export function renderTexToSvg(tex, display = true) {
  const node = htmlDoc.convert(tex, {
    display: Boolean(display),
    em: 16,
    ex: 8,
    containerWidth: 80 * 16,
  });

  // Extract the inner <svg ...>...</svg> element from <mjx-container>
  const outer = adaptor.innerHTML(node);
  const svgStart = outer.indexOf('<svg');
  const svgEnd = outer.lastIndexOf('</svg>');
  if (svgStart < 0 || svgEnd < 0) {
    throw new Error('MathJax did not produce an SVG element');
  }

  let svg = outer.slice(svgStart, svgEnd + 6);

  // Extract width/height in ex and vertical-align in ex, plus viewBox for exact baseline
  const widthMatch = svg.match(/\bwidth="([^"]+)"/);
  const heightMatch = svg.match(/\bheight="([^"]+)"/);
  const valignMatch = svg.match(/vertical-align:\s*([^;"]+)/);
  const viewBoxMatch = svg.match(/\bviewBox="([^"]+)"/);

  const widthEx = parseEx(widthMatch?.[1]);
  const heightEx = parseEx(heightMatch?.[1]);
  const valignEx = parseEx(valignMatch?.[1]);

  let minY = 0;
  let vbW = 0;
  let vbH = 0;
  if (viewBoxMatch) {
    const parts = viewBoxMatch[1].trim().split(/\s+/).map(Number);
    if (parts.length === 4 && parts.every((n) => Number.isFinite(n))) {
      minY = parts[1];
      vbW = parts[2];
      vbH = parts[3];
    }
  }

  // Ensure explicit xmlns:xlink so librsvg resolves xlink:href cleanly
  if (!svg.includes('xmlns:xlink=')) {
    svg = svg.replace('<svg ', '<svg xmlns:xlink="http://www.w3.org/1999/xlink" ');
  }

  // Strip MathJax's inline style="vertical-align:..." and set explicit pixel viewBox scaling on render
  return {
    svg,
    widthEx: widthEx > 0 ? widthEx : vbW > 0 ? vbW / 442 : 1,
    heightEx: heightEx > 0 ? heightEx : vbH > 0 ? vbH / 442 : 1,
    valignEx,
    ascentRatio: vbH > 0 ? Math.max(0, Math.min(1, -minY / vbH)) : 0.75,
  };
}
