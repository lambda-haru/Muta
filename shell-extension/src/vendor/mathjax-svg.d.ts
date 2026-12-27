export interface MathJaxSvgResult {
  svg: string;
  widthEx: number;
  heightEx: number;
  valignEx: number;
  ascentRatio: number;
}

export function renderTexToSvg(tex: string, display?: boolean): MathJaxSvgResult;
