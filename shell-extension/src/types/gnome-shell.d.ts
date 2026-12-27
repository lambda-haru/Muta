/* Ambient declarations for GNOME Shell 50 / GJS ESM modules */

declare module 'gi://GLib' {
  const GLib: any;
  export default GLib;
}

declare module 'gi://Gio' {
  const Gio: any;
  export default Gio;
}

declare module 'gi://GdkPixbuf' {
  const GdkPixbuf: any;
  export default GdkPixbuf;
}

declare module 'gi://GObject' {
  const GObject: any;
  export default GObject;
}

declare module 'gi://Clutter' {
  const Clutter: any;
  export default Clutter;
}

declare module 'gi://Meta' {
  const Meta: any;
  export default Meta;
}

declare module 'gi://Mtk' {
  const Mtk: any;
  export default Mtk;
}

declare module 'gi://Shell' {
  const Shell: any;
  export default Shell;
}

declare module 'gi://St' {
  const St: any;
  export default St;
}

declare module 'gi://Pango' {
  const Pango: any;
  export default Pango;
}

declare module 'gi://PangoCairo' {
  const PangoCairo: any;
  export default PangoCairo;
}

declare module 'gi://Rsvg' {
  const Rsvg: any;
  export default Rsvg;
}

declare module 'cairo' {
  const Cairo: any;
  export default Cairo;
}

declare module 'resource:///org/gnome/shell/extensions/extension.js' {
  export class Extension {
    metadata: any;
    uuid: string;
    path: string;
    constructor(metadata: any);
    getSettings(schema?: string): any;
    enable(): void;
    disable(): void;
  }
}

declare module 'resource:///org/gnome/shell/ui/main.js' {
  export const layoutManager: any;
  export const panel: any;
  export const wm: any;
  export const overview: any;
  export const sessionMode: any;
  export const modalCount: number;
  export function notify(title: string, body: string): void;
}

declare module 'resource:///org/gnome/shell/ui/layout.js' {
  export class PressureBarrier {
    constructor(threshold: number, timeout: number, actionMode: number);
    addBarrier(barrier: any): void;
    removeBarrier(barrier: any): void;
    connect(signal: string, cb: (...args: any[]) => any): number;
    disconnect(id: number): void;
    destroy(): void;
  }
}

declare module 'resource:///org/gnome/shell/ui/panelMenu.js' {
  export class Button {
    constructor(menuAlignment: number, nameText: string, dontCreateMenu?: boolean);
    add_child(child: any): void;
    connect(signal: string, cb: (...args: any[]) => any): number;
    destroy(): void;
  }
}

declare module 'resource:///org/gnome/shell/ui/popupMenu.js' {
  export const Ornament: {
    NONE: number;
    DOT: number;
    CHECK: number;
    HIDDEN: number;
  };
  export class PopupSeparatorMenuItem {
    constructor(text?: string);
  }
  export class PopupSubMenuMenuItem {
    menu: any;
    constructor(text: string, wantIcon?: boolean);
  }
}

declare module 'resource:///org/gnome/shell/ui/windowMenu.js' {
  export class WindowMenu {
    _buildMenu(window: any): void;
    addAction(label: string, callback: (event?: any) => void): any;
    addMenuItem(item: any, position?: number): void;
    _getMenuItems(): any[];
  }
}

declare const global: any;
declare function log(msg: string): void;
declare function logError(err: any, msg?: string): void;

declare class TextEncoder {
  encode(input?: string): Uint8Array;
}

declare class TextDecoder {
  constructor(label?: string, options?: { fatal?: boolean; ignoreBOM?: boolean });
  decode(input?: Uint8Array | ArrayBuffer): string;
}
