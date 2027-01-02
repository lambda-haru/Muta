import Cairo from 'cairo';
import GLib from 'gi://GLib';

import {
  drawOverlayItems,
  prepareOverlayItem,
  summarizePreparedItem,
} from '../dist/overlayRenderer.js';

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

// 1x1 solid blue RGBA PNG
const BLUE_PNG_B64 =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==';

function runTests() {
  const now = Date.now();
  const specs = [
    {
      id: 'txt1',
      type: 'text',
      opacity: 0.95,
      z_index: 2,
      ttl_ms: 5000,
      x: 24,
      y: 20,
      text: 'Muta 透明オーバーレイテスト\nLine 2: Click the highlighted button!',
      font_size: 16,
      bold: true,
      italic: false,
      monospace: false,
      color_rgba: [1, 1, 1, 1],
      bg_rgba: [0.08, 0.1, 0.14, 0.88],
      border_rgba: [0.38, 0.63, 0.92, 0.9],
      border_width: 1.5,
      padding: 8,
      border_radius: 8,
      max_width: 300,
      align: 'left',
      anchor: 'top_left',
      shadow: true,
    },
    {
      id: 'rect1',
      type: 'rect',
      opacity: 1.0,
      z_index: 0,
      ttl_ms: 0,
      x: 40,
      y: 120,
      width: 180,
      height: 50,
      color_rgba: [0.21, 0.52, 0.89, 1],
      fill_rgba: [0.21, 0.52, 0.89, 0.2],
      stroke_width: 3,
      border_radius: 8,
      dashed: true,
      label: '保存ボタン',
      label_color_rgba: [1, 1, 1, 1],
      label_bg_rgba: [0.21, 0.52, 0.89, 1],
    },
    {
      id: 'circ1',
      type: 'circle',
      opacity: 0.85,
      z_index: 1,
      ttl_ms: 0,
      cx: 320,
      cy: 150,
      rx: 42,
      ry: 28,
      color_rgba: [0.88, 0.11, 0.14, 1],
      fill_rgba: [0.88, 0.11, 0.14, 0.18],
      stroke_width: 3,
      dashed: false,
      label: '注目エリア',
      label_color_rgba: [1, 1, 1, 1],
      label_bg_rgba: [0.88, 0.11, 0.14, 1],
    },
    {
      id: 'arr1',
      type: 'arrow',
      opacity: 1.0,
      z_index: 3,
      ttl_ms: 0,
      x1: 240,
      y1: 70,
      x2: 180,
      y2: 130,
      color_rgba: [0.96, 0.38, 0.32, 1],
      stroke_width: 3.5,
      head_size: 14,
      dashed: false,
      label: 'ここ！',
      label_color_rgba: [1, 1, 1, 1],
      label_bg_rgba: [0.88, 0.11, 0.14, 1],
    },
    {
      id: 'line1',
      type: 'line',
      opacity: 1.0,
      z_index: 1,
      ttl_ms: 0,
      points: [
        [20, 220],
        [120, 250],
        [240, 220],
      ],
      color_rgba: [0.96, 0.83, 0.18, 1],
      stroke_width: 3,
      dashed: true,
    },
    {
      id: 'png1',
      type: 'image',
      opacity: 0.9,
      z_index: 2,
      ttl_ms: 0,
      x: 280,
      y: 210,
      width: 60,
      height: 40,
      natural_width: 1,
      natural_height: 1,
      image_kind: 'png_base64',
      png_base64: BLUE_PNG_B64,
      fit: 'fill',
      border_radius: 6,
      bg_rgba: null,
      border_rgba: [1, 1, 1, 0.8],
      border_width: 1,
    },
    {
      id: 'svg1',
      type: 'image',
      opacity: 1.0,
      z_index: 2,
      ttl_ms: 0,
      x: 360,
      y: 20,
      width: 72,
      height: 72,
      natural_width: 64,
      natural_height: 64,
      image_kind: 'svg',
      svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="28" fill="#2ec27e"/></svg>',
      fit: 'contain',
      border_radius: 0,
      bg_rgba: null,
      border_rgba: null,
      border_width: 0,
    },
  ];

  const prepared = specs.map((s) => prepareOverlayItem(s, now));
  assert(Boolean(prepared[5].rsvgHandle), 'PNG base64 image compiled into Rsvg.Handle');
  assert(Boolean(prepared[6].rsvgHandle), 'Safe inline SVG compiled into Rsvg.Handle');
  assert(prepared[0].expiresAtMs === now + 5000, 'TTL expiry timestamp calculated');

  // Layer 2 defense-in-depth rejects unsafe SVG even if sent directly
  const unsafeSvg = prepareOverlayItem(
    {
      id: 'bad_svg',
      type: 'image',
      opacity: 1,
      z_index: 0,
      ttl_ms: 0,
      x: 0,
      y: 0,
      width: 50,
      height: 50,
      natural_width: 50,
      natural_height: 50,
      image_kind: 'svg',
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
      fit: 'contain',
      border_radius: 0,
      bg_rgba: null,
      border_rgba: null,
      border_width: 0,
    },
    now
  );
  assertEqual(unsafeSvg.rsvgHandle, null, 'Layer 2 rejects unsafe SVG with <script>');

  const externalHrefSvg = prepareOverlayItem(
    {
      id: 'bad_svg_href',
      type: 'image',
      opacity: 1,
      z_index: 0,
      ttl_ms: 0,
      x: 0,
      y: 0,
      width: 50,
      height: 50,
      natural_width: 50,
      natural_height: 50,
      image_kind: 'svg',
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><image href="file:///etc/passwd" width="10" height="10"/></svg>',
      fit: 'contain',
      border_radius: 0,
      bg_rgba: null,
      border_rgba: null,
      border_width: 0,
    },
    now
  );
  assertEqual(externalHrefSvg.rsvgHandle, null, 'Layer 2 rejects SVG with file:// href');

  const styleChildBypassSvg = prepareOverlayItem(
    {
      id: 'bad_svg_style_child',
      type: 'image',
      opacity: 1,
      z_index: 0,
      ttl_ms: 0,
      x: 0,
      y: 0,
      width: 50,
      height: 50,
      natural_width: 50,
      natural_height: 50,
      image_kind: 'svg',
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><style>rect { fill: red; }<g/>rect { fill: url(#ok); }</style></svg>',
      fit: 'contain',
      border_radius: 0,
      bg_rgba: null,
      border_rgba: null,
      border_width: 0,
    },
    now
  );
  assertEqual(styleChildBypassSvg.rsvgHandle, null, 'Layer 2 rejects SVG <style> containing child tags (SEC-23)');

  const useBombSvg = prepareOverlayItem(
    {
      id: 'bad_svg_use_bomb',
      type: 'image',
      opacity: 1,
      z_index: 0,
      ttl_ms: 0,
      x: 0,
      y: 0,
      width: 50,
      height: 50,
      natural_width: 50,
      natural_height: 50,
      image_kind: 'svg',
      svg:
        '<svg xmlns="http://www.w3.org/2000/svg"><defs>' +
        '<g id="g0"><circle cx="5" cy="5" r="4"/></g>' +
        '<g id="g1"><use href="#g0"/><use href="#g0"/><use href="#g0"/><use href="#g0"/></g>' +
        '<g id="g2"><use href="#g1"/><use href="#g1"/><use href="#g1"/><use href="#g1"/></g>' +
        '<g id="g3"><use href="#g2"/><use href="#g2"/><use href="#g2"/><use href="#g2"/></g>' +
        '</defs><use href="#g3"/></svg>',
      fit: 'contain',
      border_radius: 0,
      bg_rgba: null,
      border_rgba: null,
      border_width: 0,
    },
    now
  );
  assertEqual(useBombSvg.rsvgHandle, null, 'Layer 2 rejects SVG <use> fanout bomb (SEC-23)');

  // Render at 2x HiDPI scale onto an offscreen Cairo ARGB32 surface
  const logicalW = 480;
  const logicalH = 300;
  const scale = 2;
  const surf = new Cairo.ImageSurface(Cairo.Format.ARGB32, logicalW * scale, logicalH * scale);
  const cr = new Cairo.Context(surf);
  cr.scale(scale, scale);
  drawOverlayItems(cr, logicalW, logicalH, prepared);
  surf.flush();
  cr.$dispose();

  const outPath = `/tmp/muta-overlay-gjs-test-${GLib.uuid_string_random()}.png`;
  surf.writeToPNG(outPath);
  const [ok, bytes] = GLib.file_get_contents(outPath);
  GLib.unlink(outPath);
  assert(ok && bytes.length > 500, `Rendered HiDPI overlay PNG is non-empty (${bytes.length} bytes)`);

  // Verify summary omits large base64/svg blobs
  const pngSummary = summarizePreparedItem(prepared[5], now);
  assertEqual(pngSummary.id, 'png1', 'Summary preserves id');
  assertEqual(pngSummary.image_kind, 'png_base64', 'Summary preserves image_kind');
  assert(!('png_base64' in pngSummary), 'Summary omits raw png_base64 blob');

  const txtSummary = summarizePreparedItem(prepared[0], now + 1000);
  assertEqual(txtSummary.ttl_remaining_ms, 4000, 'Summary computes ttl_remaining_ms');

  print(`overlay_gjs_test: ${passed} passed, ${failed} failed`);
  if (failed > 0) {
    imports.system.exit(1);
  }
}

runTests();
