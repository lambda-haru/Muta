import GLib from 'gi://GLib';

import type { CompositorDbusService } from './compositorDbus.js';
import type { DaemonClient } from './daemonClient.js';
import type { AiOwner, PolicyConfig, SandboxDirMode, WindowInfo } from './types.js';

export interface SandboxWindowMeta {
  sandboxId: string;
  kind: string;
  targetDir: string;
  dirMode: SandboxDirMode;
  targetOwner: AiOwner;
  originalWindowId: number;
  originalMetaWindow: any | null;
  lastX: number;
  lastY: number;
  unmanagedSignalId: number;
}

interface PendingSwap {
  sandboxId: string;
  kind: string;
  targetDir: string;
  dirMode: SandboxDirMode;
  targetOwner: AiOwner;
  originalWindowId: number;
  originalMetaWindow: any;
  rect: [number, number, number, number];
}

const NAUTILUS_PATTERNS = ['*nautilus*', 'org.gnome.nautilus*'];
const TERMINAL_PATTERNS = [
  '*ptyxis*',
  'org.gnome.terminal*',
  '*ghostty*',
  '*wezterm*',
  '*alacritty*',
  '*kitty*',
  'xterm*',
  '*konsole*',
  '*foot*',
];

export function matchesGlob(value: string, pattern: string): boolean {
  const escaped = pattern
    .toLowerCase()
    .replace(/[.+^${}()|[\]\\]/g, '\\$&')
    .replace(/\*/g, '.*')
    .replace(/\?/g, '.');
  return new RegExp(`^${escaped}$`).test(value.toLowerCase());
}

export function classifyHighPrivilege(
  appId: string,
  policy: PolicyConfig | null
): { isHighPrivilege: boolean; kind: 'nautilus' | 'terminal' | 'other' | '' } {
  const low = (appId || '').trim().toLowerCase();
  if (!low) return { isHighPrivilege: false, kind: '' };
  const patterns = policy?.windows?.high_privilege_apps ?? [
    'org.gnome.Nautilus*',
    '*nautilus*',
    'org.gnome.Ptyxis*',
    '*ptyxis*',
    'org.gnome.Terminal*',
    '*alacritty*',
    '*kitty*',
  ];
  const matched = patterns.some((p) => matchesGlob(low, p));
  if (!matched) return { isHighPrivilege: false, kind: '' };
  if (NAUTILUS_PATTERNS.some((p) => matchesGlob(low, p))) {
    return { isHighPrivilege: true, kind: 'nautilus' };
  }
  if (TERMINAL_PATTERNS.some((p) => matchesGlob(low, p))) {
    return { isHighPrivilege: true, kind: 'terminal' };
  }
  return { isHighPrivilege: true, kind: 'other' };
}

export class HandoverManager {
  private _compositor: CompositorDbusService;
  private _daemon: DaemonClient;
  private _onChanged: () => void;

  private _pendingSwaps = new Map<string, PendingSwap>();
  private _sandboxByWinId = new Map<number, SandboxWindowMeta>();
  private _parkedOriginalIds = new Set<number>();

  constructor(
    compositor: CompositorDbusService,
    daemon: DaemonClient,
    onChanged: () => void
  ) {
    this._compositor = compositor;
    this._daemon = daemon;
    this._onChanged = onChanged;
  }

  destroy(): void {
    for (const meta of this._sandboxByWinId.values()) {
      if (meta.sandboxId) {
        this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
      }
      this._restoreOriginal(meta, false);
    }
    this._sandboxByWinId.clear();
    this._pendingSwaps.clear();
    this._parkedOriginalIds.clear();
  }

  isParkedOriginal(windowId: number): boolean {
    return this._parkedOriginalIds.has(windowId);
  }

  getSandboxMeta(windowId: number): SandboxWindowMeta | undefined {
    return this._sandboxByWinId.get(windowId);
  }

  async launchSandboxedSwap(
    origWin: WindowInfo,
    kind: string,
    targetDir: string,
    dirMode: SandboxDirMode,
    targetOwner: AiOwner
  ): Promise<void> {
    const inst = await this._daemon.launchSandboxedApp(
      kind,
      targetDir,
      dirMode,
      targetOwner,
      origWin.id
    );
    this._pendingSwaps.set(inst.sandbox_id, {
      sandboxId: inst.sandbox_id,
      kind,
      targetDir: inst.target_dir,
      dirMode,
      targetOwner,
      originalWindowId: origWin.id,
      originalMetaWindow: origWin.metaWindow,
      rect: [...origWin.geometry] as [number, number, number, number],
    });
  }

  async checkBusyForReclaim(windowId: number): Promise<{ busy: boolean; processes: string[] }> {
    const meta = this._sandboxByWinId.get(windowId);
    if (!meta) return { busy: false, processes: [] };
    return this._daemon.checkSandboxBusy(meta.sandboxId);
  }

  reclaimSandboxedWindow(windowId: number, metaWindow?: any): void {
    const meta = this._sandboxByWinId.get(windowId);
    if (!meta) {
      this._compositor.setWindowOwner(windowId, 'OWNER_USER');
      return;
    }

    // Record latest position of sandbox window before closing it
    try {
      if (metaWindow && typeof metaWindow.get_frame_rect === 'function') {
        const r = metaWindow.get_frame_rect();
        meta.lastX = r.x;
        meta.lastY = r.y;
      }
    } catch {
      // Ignore if window already closing
    }

    this._sandboxByWinId.delete(windowId);
    if (meta.unmanagedSignalId && metaWindow) {
      try {
        metaWindow.disconnect(meta.unmanagedSignalId);
      } catch {
        // Already destroyed
      }
    }

    this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
    try {
      metaWindow?.delete?.(global.get_current_time());
    } catch {
      // Ignore
    }

    this._restoreOriginal(meta, true);
    this._onChanged();
  }

  private _restoreOriginal(meta: SandboxWindowMeta, activate: boolean): void {
    if (!meta.originalWindowId) return;
    this._parkedOriginalIds.delete(meta.originalWindowId);
    const orig = meta.originalMetaWindow;
    if (!orig) return;
    try {
      if (orig.is_mapped_inhibited?.()) {
        orig.uninhibit_mapped?.();
      }
      orig.show_in_window_list?.();
      if (orig.minimized) {
        orig.unminimize();
      }
      if (typeof orig.move_frame === 'function') {
        orig.move_frame(true, Math.round(meta.lastX), Math.round(meta.lastY));
      }
      if (activate && typeof orig.activate === 'function') {
        orig.activate(global.get_current_time());
      }
    } catch {
      // Original window may have been closed externally
    }
  }

  handleWindowMapped(metaWindow: any, policy: PolicyConfig | null): void {
    if (!metaWindow || typeof metaWindow.get_pid !== 'function') return;
    const pid = Number(metaWindow.get_pid());
    const winId = Number(metaWindow.get_id?.() ?? 0);
    if (!pid || !winId) return;

    const aiPids = this._compositor
      .getManagedWindows()
      .filter((w) => w.owner === 'OWNER_AI' && w.id !== winId && (w.pid ?? 0) > 0)
      .map((w) => Number(w.pid));

    this._daemon
      .matchWindowPid(pid, aiPids)
      .then((res) => {
        if (!res.matched) return;

        if (res.source === 'sandbox' && res.sandbox) {
          const sb = res.sandbox;
          const pending = this._pendingSwaps.get(sb.sandbox_id);

          if (pending) {
            this._pendingSwaps.delete(sb.sandbox_id);
            const [ox, oy, ow, oh] = pending.rect;
            const applyGeom = () => {
              try {
                if (typeof metaWindow.move_resize_frame === 'function') {
                  metaWindow.move_resize_frame(true, ox, oy, ow, oh);
                }
              } catch {
                // Ignore
              }
            };
            applyGeom();
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, 140, () => {
              applyGeom();
              return GLib.SOURCE_REMOVE;
            });

            this._compositor.setWindowOwner(winId, pending.targetOwner);

            const meta: SandboxWindowMeta = {
              sandboxId: sb.sandbox_id,
              kind: sb.kind,
              targetDir: sb.target_dir,
              dirMode: sb.dir_mode,
              targetOwner: pending.targetOwner,
              originalWindowId: pending.originalWindowId,
              originalMetaWindow: pending.originalMetaWindow,
              lastX: ox,
              lastY: oy,
              unmanagedSignalId: 0,
            };

            // Track latest position and auto-restore original if sandbox window is closed
            try {
              metaWindow.connect('position-changed', () => {
                try {
                  const r = metaWindow.get_frame_rect();
                  meta.lastX = r.x;
                  meta.lastY = r.y;
                } catch {
                  // Ignore
                }
              });
              meta.unmanagedSignalId = metaWindow.connect('unmanaged', () => {
                if (this._sandboxByWinId.has(winId)) {
                  this._sandboxByWinId.delete(winId);
                  this._daemon.closeSandbox(meta.sandboxId).catch(() => {});
                  this._restoreOriginal(meta, true);
                  this._onChanged();
                }
              });
            } catch {
              // Ignore
            }

            this._sandboxByWinId.set(winId, meta);
            this._parkedOriginalIds.add(pending.originalWindowId);
            try {
              // Suppress mapping/rendering directly at the Mutter compositor level
              // (META_COMP_EFFECT_NONE -> immediate clutter_actor_hide with no minimize
              // animation or icon-geometry race) and remove from Dock/Alt+Tab/Overview.
              if (typeof pending.originalMetaWindow?.inhibit_mapped === 'function') {
                if (!pending.originalMetaWindow.is_mapped_inhibited?.()) {
                  pending.originalMetaWindow.inhibit_mapped();
                }
              } else {
                pending.originalMetaWindow?.minimize?.();
              }
              pending.originalMetaWindow?.hide_from_window_list?.();
            } catch {
              // Ignore
            }
            this._onChanged();
            return;
          }

          // Child window spawned inside an active sandbox (e.g. terminal opened from sandboxed Nautilus)
          const inheritMode = policy?.windows?.inherit_ai_spawned_windows ?? 'sandboxed_only';
          if (inheritMode === 'sandboxed_only' || inheritMode === 'all_ai_spawned') {
            this._compositor.setWindowOwner(winId, 'OWNER_AI');
            this._sandboxByWinId.set(winId, {
              sandboxId: sb.sandbox_id,
              kind: sb.kind,
              targetDir: sb.target_dir,
              dirMode: sb.dir_mode,
              targetOwner: 'OWNER_AI',
              originalWindowId: 0,
              originalMetaWindow: null,
              lastX: 0,
              lastY: 0,
              unmanagedSignalId: 0,
            });
            this._onChanged();
          }
          return;
        }

        if (res.source === 'ai_process_tree') {
          const inheritMode = policy?.windows?.inherit_ai_spawned_windows ?? 'sandboxed_only';
          if (inheritMode === 'all_ai_spawned') {
            this._compositor.setWindowOwner(winId, 'OWNER_AI');
            this._onChanged();
          }
        }
      })
      .catch(() => {});
  }
}
