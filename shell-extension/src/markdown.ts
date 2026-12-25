import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';

import { inlineMarkdownToPango, parseMarkdownBlocks } from './markdownParser.js';

function configureWrappedLabel(label: any): void {
  label.clutter_text.line_wrap = true;
  label.clutter_text.line_wrap_mode = 2; // Pango.WrapMode.WORD_CHAR
  label.clutter_text.ellipsize = 0; // Pango.EllipsizeMode.NONE
}

function makeMarkupLabel(raw: string, styleClass: string): any {
  const label = new St.Label({ style_class: styleClass, x_expand: true });
  configureWrappedLabel(label);
  try {
    label.clutter_text.set_markup(inlineMarkdownToPango(raw));
  } catch {
    label.set_text(raw);
  }
  return label;
}

/** Render parsed Markdown blocks into a GNOME Shell St.BoxLayout widget. */
export function renderMarkdownWidget(markdown: string): any {
  const container = new St.BoxLayout({
    vertical: true,
    style_class: 'muta-md-root',
    x_expand: true,
  });

  const blocks = parseMarkdownBlocks(markdown);
  if (blocks.length === 0) {
    container.add_child(makeMarkupLabel(markdown, 'muta-chat-text'));
    return container;
  }

  for (const block of blocks) {
    if (block.type === 'heading') {
      const cls =
        block.level === 1
          ? 'muta-md-h1'
          : block.level === 2
            ? 'muta-md-h2'
            : 'muta-md-h3';
      container.add_child(makeMarkupLabel(block.text, cls));
    } else if (block.type === 'paragraph') {
      container.add_child(makeMarkupLabel(block.text, 'muta-chat-text'));
    } else if (block.type === 'hr') {
      container.add_child(new St.Widget({ style_class: 'muta-md-hr', x_expand: true }));
    } else if (block.type === 'quote') {
      const qBox = new St.BoxLayout({ vertical: true, style_class: 'muta-md-quote', x_expand: true });
      qBox.add_child(makeMarkupLabel(block.lines.join('\n'), 'muta-md-quote-text'));
      container.add_child(qBox);
    } else if (block.type === 'list') {
      const listBox = new St.BoxLayout({ vertical: true, style_class: 'muta-md-list', x_expand: true });
      for (const item of block.items) {
        const row = new St.BoxLayout({ style_class: 'muta-md-list-row', x_expand: true });
        const bullet = new St.Label({
          text: item.marker,
          style_class: 'muta-md-list-marker',
          y_align: Clutter.ActorAlign.START,
        });
        row.add_child(bullet);
        row.add_child(makeMarkupLabel(item.text, 'muta-chat-text'));
        listBox.add_child(row);
      }
      container.add_child(listBox);
    } else if (block.type === 'code') {
      const codeBox = new St.BoxLayout({ vertical: true, style_class: 'muta-md-code-box', x_expand: true });
      const topRow = new St.BoxLayout({ style_class: 'muta-md-code-header', x_expand: true });
      topRow.add_child(
        new St.Label({
          text: block.lang || 'text',
          style_class: 'muta-md-code-lang',
          x_expand: true,
        })
      );
      const copyBtn = new St.Button({ label: 'Copy', style_class: 'muta-md-copy-btn' });
      const codeContent = block.content;
      copyBtn.connect('clicked', () => {
        try {
          St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, codeContent);
          copyBtn.label = 'Copied ✓';
          GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1500, () => {
            try {
              if (!copyBtn.is_destroyed?.()) copyBtn.label = 'Copy';
            } catch {
              // Destroyed
            }
            return GLib.SOURCE_REMOVE;
          });
        } catch {
          copyBtn.label = 'Err';
        }
      });
      topRow.add_child(copyBtn);
      codeBox.add_child(topRow);

      const codeLabel = new St.Label({
        text: block.content,
        style_class: 'muta-md-code-text',
        x_expand: true,
      });
      configureWrappedLabel(codeLabel);
      codeBox.add_child(codeLabel);
      container.add_child(codeBox);
    } else if (block.type === 'table') {
      const tbl = new St.BoxLayout({ vertical: true, style_class: 'muta-md-table', x_expand: true });
      const headRow = new St.BoxLayout({ style_class: 'muta-md-table-head', x_expand: true });
      for (const h of block.headers) {
        headRow.add_child(makeMarkupLabel(`**${h}**`, 'muta-md-table-cell'));
      }
      tbl.add_child(headRow);
      for (let rIdx = 0; rIdx < block.rows.length; rIdx++) {
        const tr = new St.BoxLayout({
          style_class: rIdx % 2 === 1 ? 'muta-md-table-row muta-md-table-row-alt' : 'muta-md-table-row',
          x_expand: true,
        });
        for (const c of block.rows[rIdx]) {
          tr.add_child(makeMarkupLabel(c, 'muta-md-table-cell'));
        }
        tbl.add_child(tr);
      }
      container.add_child(tbl);
    }
  }

  return container;
}
