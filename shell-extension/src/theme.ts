export interface SidebarThemePalette {
  /** Whether the active desktop GTK/Libadwaita color scheme is dark. */
  isDark: boolean;
  /** Whether desktop High Contrast mode is enabled. */
  highContrast: boolean;
  /** System accent color as `#rrggbb` (used for buttons/fills). */
  accentHex: string;
  /** High-contrast standalone accent text color as `#rrggbb` (links, highlights). */
  accentTextHex: string;
  /** Primary body text foreground (`#rrggbb`). */
  fgHex: string;
  /** Primary heading foreground (`#rrggbb`). */
  fgHeadingHex: string;
  /** Secondary body text foreground (`#rrggbb`, quotes, h4). */
  fgSecondaryHex: string;
  /** Muted/dim text foreground (`#rrggbb`, h5/h6, completed tasks). */
  fgMutedHex: string;
  /** Inline code pill background (`#rrggbb`). */
  inlineCodeBgHex: string;
  /** Inline code pill foreground (`#rrggbb`). */
  inlineCodeFgHex: string;
  /** Math formula foreground (`#rrggbb`, used for Unicode math & MathJax SVGs). */
  mathFgHex: string;
  /** Math fallback monospace chip background (`#rrggbb`). */
  mathFallbackBgHex: string;
  /** Inline hyperlink foreground (`#rrggbb`). */
  linkFgHex: string;
}

const ACCENT_HEX_BY_ENUM: Record<number, string> = {
  0: '#3584e4', // BLUE
  1: '#2190a4', // TEAL
  2: '#3a944a', // GREEN
  3: '#c88800', // YELLOW
  4: '#e95420', // ORANGE (Ubuntu Yaru / GNOME)
  5: '#e62d42', // RED
  6: '#d56199', // PINK
  7: '#9141ac', // PURPLE
  8: '#6f8396', // SLATE
  108: '#b39169', // BROWN (Yaru Warty Brown)
};

function clampByte(n: number): number {
  return Math.max(0, Math.min(255, Math.round(n)));
}

function rgbToHex(r: number, g: number, b: number): string {
  const toHex = (v: number) => clampByte(v).toString(16).padStart(2, '0');
  return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
}

function parseHexRgb(hex: string): [number, number, number] {
  const clean = hex.replace('#', '').trim();
  if (clean.length === 6) {
    const r = parseInt(clean.slice(0, 2), 16);
    const g = parseInt(clean.slice(2, 4), 16);
    const b = parseInt(clean.slice(4, 6), 16);
    if (!Number.isNaN(r) && !Number.isNaN(g) && !Number.isNaN(b)) {
      return [r, g, b];
    }
  }
  return [0x35, 0x84, 0xe4];
}

function mixHex(hexA: string, hexB: string, weightA: number): string {
  const [ar, ag, ab] = parseHexRgb(hexA);
  const [br, bg, bb] = parseHexRgb(hexB);
  const w = Math.max(0, Math.min(1, weightA));
  return rgbToHex(ar * w + br * (1 - w), ag * w + bg * (1 - w), ab * w + bb * (1 - w));
}

function computeAccentTextHex(accentHex: string, isDark: boolean): string {
  // Mirror Libadwaita standalone `--accent-color`: lifted for dark surfaces, deepened for light surfaces
  return isDark ? mixHex(accentHex, '#ffffff', 0.62) : mixHex(accentHex, '#000000', 0.84);
}

/** Construct a GTK4/Libadwaita-aligned theme palette for a given light/dark + accent state. */
export function buildSidebarThemePalette(
  isDark: boolean,
  accentHex = '#3584e4',
  highContrast = false
): SidebarThemePalette {
  const accentTextHex = computeAccentTextHex(accentHex, isDark);
  if (isDark) {
    return {
      isDark: true,
      highContrast,
      accentHex,
      accentTextHex,
      fgHex: '#f6f6f7',
      fgHeadingHex: '#ffffff',
      fgSecondaryHex: '#deddda',
      fgMutedHex: '#9a9996',
      inlineCodeBgHex: '#3a3a3f',
      inlineCodeFgHex: '#f6f6f7',
      mathFgHex: '#f6f6f7',
      mathFallbackBgHex: '#3a3a3f',
      linkFgHex: accentTextHex,
    };
  }
  return {
    isDark: false,
    highContrast,
    accentHex,
    accentTextHex,
    fgHex: '#222226',
    fgHeadingHex: '#18181b',
    fgSecondaryHex: '#3d3846',
    fgMutedHex: '#5e5c64',
    inlineCodeBgHex: '#e6e6eb',
    inlineCodeFgHex: '#222226',
    mathFgHex: '#222226',
    mathFallbackBgHex: '#e6e6eb',
    linkFgHex: accentTextHex,
  };
}

export const DEFAULT_DARK_THEME: SidebarThemePalette = buildSidebarThemePalette(true, '#3584e4', false);
export const DEFAULT_LIGHT_THEME: SidebarThemePalette = buildSidebarThemePalette(false, '#3584e4', false);

function readRuntimeAccentHex(stSettings: any, themeContext?: any): string {
  try {
    const res = themeContext?.get_accent_color?.();
    const color = Array.isArray(res) ? res[0] : res;
    if (
      color &&
      typeof color.red === 'number' &&
      typeof color.green === 'number' &&
      typeof color.blue === 'number'
    ) {
      return rgbToHex(color.red, color.green, color.blue);
    }
  } catch {
    // Fall back to enum lookup below
  }

  try {
    const code = Number(stSettings?.accent_color);
    if (Object.prototype.hasOwnProperty.call(ACCENT_HEX_BY_ENUM, code)) {
      return ACCENT_HEX_BY_ENUM[code];
    }
  } catch {
    // Ignore
  }
  return '#3584e4';
}

/**
 * Resolve the active desktop GTK4/Libadwaita theme state from `St.Settings` & `St.ThemeContext`.
 * Matches `Adw.StyleManager` resolution:
 * - `PREFER_DARK` -> dark
 * - `PREFER_LIGHT` -> light
 * - `DEFAULT` -> dark only when `gtk-theme` ends with `-dark` / `:dark`, otherwise light
 */
export function resolveSidebarTheme(
  stSettings: any,
  themeContext?: any,
  colorSchemeEnum?: { PREFER_DARK?: number; PREFER_LIGHT?: number }
): SidebarThemePalette {
  try {
    if (!stSettings) return DEFAULT_DARK_THEME;
    const scheme = stSettings.color_scheme;
    const gtkTheme = String(stSettings.gtk_theme ?? '').toLowerCase();
    const preferDark = colorSchemeEnum?.PREFER_DARK ?? 1;
    const preferLight = colorSchemeEnum?.PREFER_LIGHT ?? 2;

    const isDark =
      scheme === preferDark ||
      (scheme !== preferLight && (gtkTheme.endsWith('-dark') || gtkTheme.endsWith(':dark')));
    const highContrast = Boolean(stSettings.high_contrast);
    const accentHex = readRuntimeAccentHex(stSettings, themeContext);
    return buildSidebarThemePalette(isDark, accentHex, highContrast);
  } catch {
    return DEFAULT_DARK_THEME;
  }
}

/** Return the root CSS classes representing the current GTK theme state. */
export function getThemeStyleClasses(theme: Pick<SidebarThemePalette, 'isDark' | 'highContrast'>): string {
  const base = theme.isDark ? 'muta-theme-dark' : 'muta-theme-light';
  return theme.highContrast ? `${base} muta-theme-hc` : base;
}

/** Stable comparison signature for detecting meaningful desktop theme changes. */
export function getThemeSignature(theme: SidebarThemePalette): string {
  return `${theme.isDark ? 'D' : 'L'}:${theme.highContrast ? 'HC' : 'N'}:${theme.accentHex}`;
}
