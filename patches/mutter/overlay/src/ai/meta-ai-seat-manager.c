/*
 * Muta AI Seat Manager — Layer 1 compositor policy enforcement & seat1 orchestration.
 */

#include "config.h"

#include "ai/meta-ai-seat-manager-private.h"
#include "ai/meta-ai-wayland-seat.h"
#include "meta/meta-ai-seat-manager.h"

#include <cairo.h>
#include <errno.h>
#include <gio/gunixinputstream.h>
#include <glib-unix.h>
#include <math.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include "compositor/compositor-private.h"
#include "compositor/meta-window-actor-private.h"
#include "compositor/meta-window-drag.h"
#include "core/display-private.h"
#include "core/window-private.h"
#include "meta/meta-context.h"
#include "meta/meta-window-actor.h"
#include "wayland/meta-wayland-data-source.h"
#include "wayland/meta-wayland-pointer.h"
#include "wayland/meta-wayland-private.h"
#include "wayland/meta-wayland-seat.h"
#include "wayland/meta-wayland-surface-private.h"
#include "wayland/meta-wayland-text-input.h"
#include "wayland/meta-wayland-xdg-foreign.h"
#include "wayland/meta-wayland-xdg-shell.h"

struct _MetaAiSeatManager
{
  GObject parent_instance;

  MetaDisplay *display; /* weak ref via display lifetime */
  MetaAiWaylandSeat *ai_seat;

  gboolean read_scope_all;
  MetaAiOwner xwayland_owner;
  gboolean xwayland_paused;
  gboolean seat_locked;
  int inherit_mode; /* 0=off, 1=sandboxed_only (default), 2=all_ai_spawned */
  gboolean boost_active;
  char **denied_app_patterns; /* lowercased glob patterns synced from Layer 2/3 policy (SEC-21) */

  MetaWindow *ai_focus_window;
  double last_abs_x;
  double last_abs_y;
  uint64_t pointer_guard_window_id;
  int64_t pointer_guard_until_us;
  int64_t last_intervened_us;
  uint64_t last_intervened_window_id;
  pid_t last_seat1_pid;
  MetaAiOwner last_seat1_owner;
  int64_t last_seat1_us;
  pid_t last_seat0_pid;
  int64_t last_seat0_us;
  GHashTable *clipboard; /* char *mime -> GBytes * */
  uint64_t clipboard_serial;
  struct wl_client *capture_clipboard_client;
  guint capture_clipboard_timeout_id;
};

enum
{
  SIGNAL_USER_INTERVENED,
  SIGNAL_AI_CURSOR_MOVED,
  LAST_SIGNAL
};

static guint signals[LAST_SIGNAL] = { 0 };

G_DEFINE_FINAL_TYPE (MetaAiSeatManager, meta_ai_seat_manager, G_TYPE_OBJECT)

GQuark
meta_ai_seat_error_quark (void)
{
  return g_quark_from_static_string ("meta-ai-seat-error-quark");
}

static void
meta_ai_seat_manager_dispose (GObject *object)
{
  MetaAiSeatManager *self = META_AI_SEAT_MANAGER (object);

  meta_ai_seat_manager_end_clipboard_capture (self);
  meta_ai_seat_manager_shutdown (self);
  g_clear_pointer (&self->denied_app_patterns, g_strfreev);
  g_clear_pointer (&self->clipboard, g_hash_table_destroy);

  G_OBJECT_CLASS (meta_ai_seat_manager_parent_class)->dispose (object);
}

static void
meta_ai_seat_manager_class_init (MetaAiSeatManagerClass *klass)
{
  GObjectClass *object_class = G_OBJECT_CLASS (klass);

  object_class->dispose = meta_ai_seat_manager_dispose;

  /**
   * MetaAiSeatManager::user-intervened:
   * @manager: the #MetaAiSeatManager
   * @window_id: ID of the OWNER_SHARED window preempted by seat0
   */
  signals[SIGNAL_USER_INTERVENED] =
    g_signal_new ("user-intervened",
                  G_TYPE_FROM_CLASS (klass),
                  G_SIGNAL_RUN_LAST,
                  0, NULL, NULL, NULL,
                  G_TYPE_NONE, 1,
                  G_TYPE_UINT64);

  /**
   * MetaAiSeatManager::ai-cursor-moved:
   * @manager: the #MetaAiSeatManager
   * @window_id: target window ID
   * @abs_x: cursor X coordinate
   * @abs_y: cursor Y coordinate
   * @visible: whether the AI virtual cursor should be visible
   */
  signals[SIGNAL_AI_CURSOR_MOVED] =
    g_signal_new ("ai-cursor-moved",
                  G_TYPE_FROM_CLASS (klass),
                  G_SIGNAL_RUN_LAST,
                  0, NULL, NULL, NULL,
                  G_TYPE_NONE, 4,
                  G_TYPE_UINT64,
                  G_TYPE_DOUBLE,
                  G_TYPE_DOUBLE,
                  G_TYPE_BOOLEAN);
}

static void
meta_ai_seat_manager_init (MetaAiSeatManager *self)
{
  self->read_scope_all = FALSE;
  self->xwayland_owner = META_AI_OWNER_USER;
  self->xwayland_paused = FALSE;
  self->seat_locked = FALSE;
  self->inherit_mode = 1; /* sandboxed_only: xdg_activation enabled, PID heuristic off */
  self->boost_active = FALSE;
  self->denied_app_patterns = NULL;
  self->clipboard = g_hash_table_new_full (g_str_hash, g_str_equal,
                                           g_free, (GDestroyNotify) g_bytes_unref);
  self->clipboard_serial = 1;
  self->capture_clipboard_client = NULL;
  self->capture_clipboard_timeout_id = 0;
}

static gboolean
match_protected_or_denied_id (MetaAiSeatManager *manager,
                              const char        *raw_id)
{
  static const char * const hard_tokens[] = {
    "org.muta.aidesktop.settings",
    "muta-settings",
    "gcr-prompter",
    "polkit-gnome-authentication-agent",
    "polkit-kde-authentication-agent",
    "polkit-mate-authentication-agent",
    "lxpolkit",
    "hyprpolkitagent",
    "xdg-desktop-portal",
    "portalhelper",
    "pinentry",
    "ssh-askpass",
  };
  g_autofree char *low = NULL;

  if (!raw_id || raw_id[0] == '\0')
    return FALSE;

  low = g_ascii_strdown (raw_id, -1);
  for (size_t i = 0; i < G_N_ELEMENTS (hard_tokens); i++)
    {
      if (strstr (low, hard_tokens[i]) != NULL)
        return TRUE;
    }

  if (manager && manager->denied_app_patterns)
    {
      for (char **p = manager->denied_app_patterns; *p != NULL; p++)
        {
          if (**p != '\0' && g_pattern_match_simple (*p, low))
            return TRUE;
        }
    }

  return FALSE;
}

static gboolean
is_protected_or_denied_window (MetaAiSeatManager *manager,
                               MetaWindow        *window)
{
  if (!window)
    return FALSE;

  if (match_protected_or_denied_id (manager, meta_window_get_gtk_application_id (window)))
    return TRUE;

  if (match_protected_or_denied_id (manager, meta_window_get_wm_class (window)))
    return TRUE;

  return FALSE;
}

static MetaWaylandCompositor *
get_wayland_compositor (MetaAiSeatManager *self)
{
  MetaContext *context;

  if (!self->display)
    return NULL;

  context = meta_display_get_context (self->display);
  if (!context)
    return NULL;

  return meta_context_get_wayland_compositor (context);
}

static void
ensure_ai_wayland_seat (MetaAiSeatManager *self)
{
  if (!self->ai_seat)
    {
      MetaWaylandCompositor *compositor = get_wayland_compositor (self);
      if (compositor)
        self->ai_seat = meta_ai_wayland_seat_new (compositor);
    }
}

MetaAiSeatManager *
meta_ai_seat_manager_new (MetaDisplay *display)
{
  MetaAiSeatManager *self = g_object_new (META_TYPE_AI_SEAT_MANAGER, NULL);

  self->display = display;
  ensure_ai_wayland_seat (self);
  return self;
}

static void set_ai_focus_window (MetaAiSeatManager *self,
                                 MetaWindow        *window);

void
meta_ai_seat_manager_shutdown (MetaAiSeatManager *self)
{
  if (!self)
    return;

  set_ai_focus_window (self, NULL);

  g_clear_pointer (&self->ai_seat, meta_ai_wayland_seat_free);
  self->display = NULL;
}

void
meta_ai_seat_manager_on_window_unmanaged (MetaAiSeatManager *manager,
                                          MetaWindow        *window)
{
  MetaWaylandSurface *surf;

  if (!manager || !window)
    return;

  if (manager->ai_focus_window == window)
    set_ai_focus_window (manager, NULL);

  surf = meta_window_get_wayland_surface (window);
  if (surf && manager->ai_seat)
    meta_ai_wayland_seat_unfocus_surface (manager->ai_seat, surf);
}

static MetaWindow *
find_window_by_id (MetaAiSeatManager *self,
                   uint64_t           window_id)
{
  g_autoptr (GList) windows = NULL;
  GList *l;

  if (!self->display)
    return NULL;

  windows = meta_display_list_all_windows (self->display);
  for (l = windows; l; l = l->next)
    {
      MetaWindow *win = l->data;
      if (meta_window_get_id (win) == window_id)
        return win;
    }
  return NULL;
}

static void
set_ai_focus_window (MetaAiSeatManager *self,
                     MetaWindow        *window)
{
  if (self->ai_focus_window == window)
    return;

  if (self->ai_focus_window)
    {
      MetaWindow *old = self->ai_focus_window;
      g_object_remove_weak_pointer (G_OBJECT (old),
                                    (gpointer *) &self->ai_focus_window);
      self->ai_focus_window = NULL;
      meta_window_set_ai_focus_internal (old, FALSE);
    }

  self->ai_focus_window = window;

  if (self->ai_focus_window)
    {
      g_object_add_weak_pointer (G_OBJECT (self->ai_focus_window),
                                 (gpointer *) &self->ai_focus_window);
      meta_window_set_ai_focus_internal (self->ai_focus_window, TRUE);
    }
}

static gboolean
is_transient_descendant_of (MetaWindow *candidate,
                            MetaWindow *ancestor)
{
  MetaWindow *cur = candidate;
  int depth = 0;

  while (cur && depth++ < 8)
    {
      MetaWindow *parent = meta_window_get_transient_for (cur);
      if (parent == ancestor)
        return TRUE;
      cur = parent;
    }
  return FALSE;
}

static void
dismiss_ai_popups_for_window (MetaAiSeatManager *self,
                              MetaWindow        *window)
{
  MetaWaylandCompositor *compositor;
  g_autoptr (GList) all = NULL;
  gboolean dismissed = FALSE;

  if (!self->display || !window)
    return;

  all = meta_display_list_all_windows (self->display);
  for (GList *l = all; l; l = l->next)
    {
      MetaWindow *w = l->data;
      if (w == window || !is_transient_descendant_of (w, window))
        continue;
      MetaWaylandSurface *child_surf = meta_window_get_wayland_surface (w);
      if (child_surf)
        {
          if (self->ai_seat)
            meta_ai_wayland_seat_unfocus_surface (self->ai_seat, child_surf);
          if (meta_wayland_xdg_popup_ai_dismiss (child_surf))
            dismissed = TRUE;
        }
    }

  compositor = get_wayland_compositor (self);
  if (dismissed && compositor && compositor->wayland_display)
    wl_display_flush_clients (compositor->wayland_display);
}

static MetaWindow *
find_popup_hit_for_window (MetaAiSeatManager *self,
                           MetaWindow        *parent_window,
                           double             abs_x,
                           double             abs_y)
{
  g_autoptr (GList) all = NULL;
  MetaWindow *hit = NULL;

  if (!self->display || !parent_window)
    return NULL;

  all = meta_display_list_all_windows (self->display);
  for (GList *l = all; l; l = l->next)
    {
      MetaWindow *w = l->data;
      MtkRectangle r;

      if (w == parent_window || !is_transient_descendant_of (w, parent_window))
        continue;
      if (!meta_window_get_wayland_surface (w))
        continue;
      meta_window_get_frame_rect (w, &r);
      if (r.width <= 0 || r.height <= 0)
        continue;
      if (abs_x >= r.x && abs_x < r.x + r.width &&
          abs_y >= r.y && abs_y < r.y + r.height)
        {
          hit = w;
        }
    }
  return hit;
}

#define AI_POINTER_MOTION_GUARD_US 80000

static void
arm_pointer_motion_guard (MetaAiSeatManager *manager,
                          uint64_t           window_id,
                          int64_t            duration_us)
{
  int64_t until = g_get_monotonic_time () + duration_us;
  manager->pointer_guard_window_id = window_id;
  if (until > manager->pointer_guard_until_us)
    manager->pointer_guard_until_us = until;
}

static void
clear_pointer_motion_guard (MetaAiSeatManager *manager)
{
  manager->pointer_guard_window_id = 0;
  manager->pointer_guard_until_us = 0;
}

static void
apply_owner_to_window (MetaAiSeatManager *self,
                       MetaWindow        *window,
                       MetaAiOwner        owner)
{
  gboolean readable = meta_window_get_ai_readable (window);
  MetaAiSharedMode mode = meta_window_get_ai_shared_mode (window);

  meta_window_set_ai_state_internal (window, owner, readable, FALSE, mode);

  if (owner == META_AI_OWNER_AI)
    {
      MetaWaylandCompositor *compositor = get_wayland_compositor (self);
      MetaWaylandSurface *surf = meta_window_get_wayland_surface (window);

      /* Immediately detach seat0 keyboard/IME focus if the user was focused on this window */
      if (self->display && self->display->focus_window == window)
        {
          meta_display_unset_input_focus (self->display,
                                          meta_display_get_current_time (self->display));
        }

      /* Also detach any active seat0 pointer hover on this window */
      if (surf && compositor && compositor->seat && compositor->seat->pointer &&
          meta_wayland_pointer_get_focus_surface (compositor->seat->pointer) == surf)
        {
          meta_wayland_pointer_focus_surface (compositor->seat->pointer, NULL);
        }
    }

  if (owner == META_AI_OWNER_USER)
    {
      if (self->pointer_guard_window_id == meta_window_get_id (window))
        clear_pointer_motion_guard (self);
      MetaWaylandSurface *surf = meta_window_get_wayland_surface (window);
      if (surf && self->ai_seat)
        meta_ai_wayland_seat_unfocus_surface (self->ai_seat, surf);

      /* Dismiss open AI popup menus and return all transient children to USER */
      dismiss_ai_popups_for_window (self, window);
      if (self->display)
        {
          g_autoptr (GList) all = meta_display_list_all_windows (self->display);
          for (GList *l = all; l; l = l->next)
            {
              MetaWindow *w = l->data;
              if (w != window && is_transient_descendant_of (w, window))
                {
                  meta_window_set_ai_state_internal (w,
                                                     META_AI_OWNER_USER,
                                                     meta_window_get_ai_readable (w),
                                                     FALSE,
                                                     meta_window_get_ai_shared_mode (w));
                  if (self->ai_focus_window == w)
                    set_ai_focus_window (self, NULL);
                }
            }
        }

      if (self->ai_focus_window == window)
        set_ai_focus_window (self, NULL);
    }
}

/**
 * meta_ai_seat_manager_set_window_owner:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @owner: new #MetaAiOwner
 * @error: return location for a #GError
 *
 * Transitions ownership of @window_id. If the window is an XWayland client,
 * all XWayland windows transition together as a single ownership group.
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_set_window_owner (MetaAiSeatManager  *manager,
                                       uint64_t            window_id,
                                       MetaAiOwner         owner,
                                       GError            **error)
{
  MetaWindow *target;
  MetaAiOwner prev_owner;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  target = find_window_by_id (manager, window_id);
  if (!target)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_NOT_FOUND,
                   "Window %" G_GUINT64_FORMAT " not found", window_id);
      return FALSE;
    }

  if (is_protected_or_denied_window (manager, target) && owner != META_AI_OWNER_USER)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: protected or policy-denied window cannot be transferred to AI");
      return FALSE;
    }

  prev_owner = meta_window_get_ai_owner (target);

  /* Clear emergency lock when user explicitly hands a window back to AI */
  if (owner != META_AI_OWNER_USER)
    manager->seat_locked = FALSE;

  if (meta_window_get_client_type (target) == META_WINDOW_CLIENT_TYPE_X11)
    {
      g_autoptr (GList) all = meta_display_list_all_windows (manager->display);
      GList *l;

      manager->xwayland_owner = owner;
      manager->xwayland_paused = FALSE;
      for (l = all; l; l = l->next)
        {
          MetaWindow *w = l->data;
          if (meta_window_get_client_type (w) == META_WINDOW_CLIENT_TYPE_X11)
            {
              if (is_protected_or_denied_window (manager, w) && owner != META_AI_OWNER_USER)
                continue;
              apply_owner_to_window (manager, w, owner);
            }
        }
    }
  else
    {
      apply_owner_to_window (manager, target, owner);
    }

  if (owner != META_AI_OWNER_USER)
    {
      set_ai_focus_window (manager, target);
    }
  else if (prev_owner != META_AI_OWNER_USER && manager->display)
    {
      /* Immediately restore clean seat0 focus/activation when reclaiming a window */
      meta_window_activate (target, meta_display_get_current_time (manager->display));
    }

  return TRUE;
}

/**
 * meta_ai_seat_manager_set_window_readable:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @readable: whether AI may observe this window
 */
void
meta_ai_seat_manager_set_window_readable (MetaAiSeatManager *manager,
                                          uint64_t           window_id,
                                          gboolean           readable)
{
  MetaWindow *target;

  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  target = find_window_by_id (manager, window_id);
  if (!target)
    return;

  if (is_protected_or_denied_window (manager, target) && readable)
    return;

  meta_window_set_ai_state_internal (target,
                                     meta_window_get_ai_owner (target),
                                     readable,
                                     meta_window_is_ai_paused_by_user (target),
                                     meta_window_get_ai_shared_mode (target));
}

/**
 * meta_ai_seat_manager_set_read_scope:
 * @manager: a #MetaAiSeatManager
 * @all_windows: %TRUE for all_windows, %FALSE for flagged_only
 */
void
meta_ai_seat_manager_set_read_scope (MetaAiSeatManager *manager,
                                     gboolean           all_windows)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));
  manager->read_scope_all = !!all_windows;
}

/**
 * meta_ai_seat_manager_get_read_scope:
 * @manager: a #MetaAiSeatManager
 *
 * Returns: %TRUE if all_windows read scope is active.
 */
gboolean
meta_ai_seat_manager_get_read_scope (MetaAiSeatManager *manager)
{
  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);
  return manager->read_scope_all;
}

/**
 * meta_ai_seat_manager_set_shared_mode:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @mode: #MetaAiSharedMode
 */
void
meta_ai_seat_manager_set_shared_mode (MetaAiSeatManager *manager,
                                      uint64_t           window_id,
                                      MetaAiSharedMode   mode)
{
  MetaWindow *target;

  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  target = find_window_by_id (manager, window_id);
  if (!target)
    return;

  meta_window_set_ai_state_internal (target,
                                     meta_window_get_ai_owner (target),
                                     meta_window_get_ai_readable (target),
                                     meta_window_is_ai_paused_by_user (target),
                                     mode);
}

/**
 * meta_ai_seat_manager_resume_shared_window:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 *
 * Clears PAUSED_BY_USER on an OWNER_SHARED window and unlocks seat1.
 *
 * Returns: %TRUE if resumed.
 */
gboolean
meta_ai_seat_manager_resume_shared_window (MetaAiSeatManager *manager,
                                           uint64_t           window_id)
{
  MetaWindow *target;
  MetaAiOwner owner;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  target = find_window_by_id (manager, window_id);
  if (!target)
    return FALSE;

  owner = meta_window_get_ai_owner (target);
  if (owner != META_AI_OWNER_SHARED &&
      !(owner == META_AI_OWNER_AI && meta_window_is_ai_paused_by_user (target)))
    return FALSE;

  /* Only clear seat_locked for this explicitly resumed window; all other windows
   * paused by emergency stop remain individually paused until resumed (FUNC-17).
   */
  manager->seat_locked = FALSE;
  if (meta_window_get_client_type (target) == META_WINDOW_CLIENT_TYPE_X11)
    manager->xwayland_paused = FALSE;
  meta_window_set_ai_state_internal (target,
                                     owner,
                                     meta_window_get_ai_readable (target),
                                     FALSE,
                                     meta_window_get_ai_shared_mode (target));
  return TRUE;
}

/**
 * meta_ai_seat_manager_pause_shared_window:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 *
 * Sets PAUSED_BY_USER on an OWNER_SHARED window (used for Boost global mediation).
 *
 * Returns: %TRUE if paused.
 */
gboolean
meta_ai_seat_manager_pause_shared_window (MetaAiSeatManager *manager,
                                          uint64_t           window_id)
{
  MetaWindow *target;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  target = find_window_by_id (manager, window_id);
  if (!target || meta_window_get_ai_owner (target) != META_AI_OWNER_SHARED)
    return FALSE;

  meta_window_set_ai_state_internal (target,
                                     META_AI_OWNER_SHARED,
                                     meta_window_get_ai_readable (target),
                                     TRUE,
                                     meta_window_get_ai_shared_mode (target));
  return TRUE;
}

/**
 * meta_ai_seat_manager_set_inherit_mode:
 * @manager: a #MetaAiSeatManager
 * @mode: 0 = off, 1 = sandboxed_only (xdg_activation only), 2 = all_ai_spawned (+ PID heuristic)
 */
void
meta_ai_seat_manager_set_inherit_mode (MetaAiSeatManager *manager,
                                       int                mode)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));
  manager->inherit_mode = CLAMP (mode, 0, 2);
}

/**
 * meta_ai_seat_manager_set_boost_active:
 * @manager: a #MetaAiSeatManager
 * @active: whether Boost full-desktop mode is currently active
 */
void
meta_ai_seat_manager_set_boost_active (MetaAiSeatManager *manager,
                                       gboolean           active)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));
  manager->boost_active = !!active;
}

/**
 * meta_ai_seat_manager_set_denied_app_patterns:
 * @manager: a #MetaAiSeatManager
 * @patterns: (array zero-terminated=1) (nullable): glob patterns denied by policy
 *
 * Syncs `app_read_rules` deny patterns into Layer 1 so XWayland, transient_for,
 * xdg_activation, and popup compositing never auto-assign AI ownership or capture
 * policy-denied apps (SEC-21).
 */
void
meta_ai_seat_manager_set_denied_app_patterns (MetaAiSeatManager  *manager,
                                              const char * const *patterns)
{
  GPtrArray *arr;

  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  g_clear_pointer (&manager->denied_app_patterns, g_strfreev);
  if (patterns)
    {
      arr = g_ptr_array_new ();
      for (size_t i = 0; patterns[i] != NULL; i++)
        {
          if (patterns[i][0] != '\0')
            g_ptr_array_add (arr, g_ascii_strdown (patterns[i], -1));
        }
      g_ptr_array_add (arr, NULL);
      manager->denied_app_patterns = (char **) g_ptr_array_free (arr, FALSE);
    }

  /* Immediately revoke AI ownership / readable flag on any newly denied window */
  if (manager->display)
    {
      g_autoptr (GList) all = meta_display_list_all_windows (manager->display);
      for (GList *l = all; l; l = l->next)
        {
          MetaWindow *w = l->data;
          if (!is_protected_or_denied_window (manager, w))
            continue;
          if (meta_window_get_ai_owner (w) != META_AI_OWNER_USER ||
              meta_window_get_ai_readable (w))
            {
              apply_owner_to_window (manager, w, META_AI_OWNER_USER);
            }
        }
    }
}

static MetaWindow *
validate_ai_input_target (MetaAiSeatManager  *manager,
                          uint64_t            window_id,
                          GError            **error)
{
  MetaWindow *window;
  MetaAiOwner owner;

  if (manager->seat_locked)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: seat1 is locked by emergency stop");
      return NULL;
    }

  window = find_window_by_id (manager, window_id);
  if (!window)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_NOT_FOUND,
                   "Window %" G_GUINT64_FORMAT " not found", window_id);
      return NULL;
    }

  if (is_protected_or_denied_window (manager, window))
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: input injection into protected or denied window blocked");
      return NULL;
    }

  owner = meta_window_get_ai_owner (window);
  if (owner == META_AI_OWNER_USER)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: input injection into OWNER_USER window blocked");
      return NULL;
    }

  if ((owner == META_AI_OWNER_SHARED || owner == META_AI_OWNER_AI) &&
      meta_window_is_ai_paused_by_user (window))
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PAUSED_BY_USER,
                   "ERR_PAUSED_BY_USER: window is paused due to user intervention or emergency stop");
      return NULL;
    }

  /* Reject injection ONLY when seat0 is actively dragging this same OWNER_SHARED window.
   * Dragging a different window — or moving an OWNER_AI window (where coordinates are
   * window-relative and resizing is blocked) — must never interrupt AI operations.
   */
  if (owner == META_AI_OWNER_SHARED &&
      manager->display && manager->display->compositor)
    {
      MetaWindowDrag *drag =
        meta_compositor_get_current_window_drag (manager->display->compositor);
      if (drag && meta_window_drag_get_window (drag) == window)
        {
          g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_SEAT_GRABBED,
                       "ERR_SEAT_GRABBED: compositor drag active on this shared window");
          return NULL;
        }
    }

  set_ai_focus_window (manager, window);
  {
    pid_t wpid = meta_window_get_pid (window);
    if (wpid > 0)
      {
        manager->last_seat1_pid = wpid;
        manager->last_seat1_owner = owner;
        manager->last_seat1_us = g_get_monotonic_time ();
      }
  }
  return window;
}

/**
 * meta_ai_seat_manager_inject_pointer_move:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @rel_x: window-relative X coordinate
 * @rel_y: window-relative Y coordinate
 * @error: return location for a #GError
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_pointer_move (MetaAiSeatManager  *manager,
                                          uint64_t            window_id,
                                          double              rel_x,
                                          double              rel_y,
                                          GError            **error)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;
  MtkRectangle rect;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  meta_window_get_frame_rect (window, &rect);
  {
    double abs_x = (double) rect.x + rel_x;
    double abs_y = (double) rect.y + rel_y;
    MetaWindow *popup_hit = find_popup_hit_for_window (manager, window, abs_x, abs_y);
    MetaWindow *target_win = popup_hit ? popup_hit : window;

    manager->last_abs_x = abs_x;
    manager->last_abs_y = abs_y;

    surface = meta_window_get_wayland_surface (target_win);
    if (surface && manager->ai_seat)
      {
        float sx = (float) rel_x;
        float sy = (float) rel_y;
        meta_wayland_surface_get_relative_coordinates (surface,
                                                       (float) abs_x,
                                                       (float) abs_y,
                                                       &sx, &sy);
        meta_ai_wayland_seat_pointer_move (manager->ai_seat, surface,
                                           (double) sx, (double) sy);
        if (meta_ai_wayland_seat_has_pressed_buttons (manager->ai_seat))
          arm_pointer_motion_guard (manager, window_id, AI_POINTER_MOTION_GUARD_US);
      }

    g_signal_emit (manager, signals[SIGNAL_AI_CURSOR_MOVED], 0,
                   window_id, abs_x, abs_y, TRUE);
  }
  return TRUE;
}

/**
 * meta_ai_seat_manager_inject_pointer_button_at:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @rel_x: window-relative X coordinate
 * @rel_y: window-relative Y coordinate
 * @button: button index (1=left, 2=middle, 3=right) or Linux BTN_* code
 * @pressed: %TRUE for press, %FALSE for release
 * @error: return location for a #GError
 *
 * Atomically positions seat1 at (@rel_x, @rel_y) and injects a pointer button
 * event within a single Wayland pointer frame while guarding against stray
 * seat0 hover motion on OWNER_SHARED windows.
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_pointer_button_at (MetaAiSeatManager  *manager,
                                               uint64_t            window_id,
                                               double              rel_x,
                                               double              rel_y,
                                               uint32_t            button,
                                               gboolean            pressed,
                                               GError            **error)
{
  MetaWindow *window;
  MetaWindow *popup_hit;
  MetaWindow *target_win;
  MetaWaylandSurface *surface;
  MtkRectangle rect;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  meta_window_get_frame_rect (window, &rect);
  {
    double abs_x = (double) rect.x + rel_x;
    double abs_y = (double) rect.y + rel_y;

    manager->last_abs_x = abs_x;
    manager->last_abs_y = abs_y;

    popup_hit = find_popup_hit_for_window (manager, window, abs_x, abs_y);
    if (!popup_hit && pressed)
      {
        /* Clicking outside any open popup dismisses it before hitting main window */
        dismiss_ai_popups_for_window (manager, window);
      }

    target_win = popup_hit ? popup_hit : window;
    surface = meta_window_get_wayland_surface (target_win);
    arm_pointer_motion_guard (manager, window_id, AI_POINTER_MOTION_GUARD_US);

    if (surface && manager->ai_seat)
      {
        float sx = (float) rel_x;
        float sy = (float) rel_y;
        meta_wayland_surface_get_relative_coordinates (surface,
                                                       (float) abs_x,
                                                       (float) abs_y,
                                                       &sx, &sy);
        meta_ai_wayland_seat_pointer_button_at (manager->ai_seat, surface,
                                                (double) sx, (double) sy,
                                                button, pressed);
      }

    g_signal_emit (manager, signals[SIGNAL_AI_CURSOR_MOVED], 0,
                   window_id, abs_x, abs_y, TRUE);
  }
  return TRUE;
}

/**
 * meta_ai_seat_manager_inject_pointer_button:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @button: button index (1=left, 2=middle, 3=right) or Linux BTN_* code
 * @pressed: %TRUE for press, %FALSE for release
 * @error: return location for a #GError
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_pointer_button (MetaAiSeatManager  *manager,
                                            uint64_t            window_id,
                                            uint32_t            button,
                                            gboolean            pressed,
                                            GError            **error)
{
  MetaWindow *window;
  MetaWindow *popup_hit;
  MetaWindow *target_win;
  MetaWaylandSurface *surface;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  popup_hit = find_popup_hit_for_window (manager, window,
                                         manager->last_abs_x,
                                         manager->last_abs_y);
  if (!popup_hit && pressed)
    {
      /* Clicking outside any open popup dismisses it before hitting main window */
      dismiss_ai_popups_for_window (manager, window);
    }

  target_win = popup_hit ? popup_hit : window;
  surface = meta_window_get_wayland_surface (target_win);
  arm_pointer_motion_guard (manager, window_id, AI_POINTER_MOTION_GUARD_US);
  if (surface && manager->ai_seat)
    meta_ai_wayland_seat_pointer_button (manager->ai_seat, surface, button, pressed);

  return TRUE;
}

/**
 * meta_ai_seat_manager_inject_pointer_scroll_at:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @rel_x: window-relative X coordinate
 * @rel_y: window-relative Y coordinate
 * @dx: horizontal wheel notches (+right / -left)
 * @dy: vertical wheel notches (+down / -up)
 * @error: return location for a #GError
 *
 * Atomically positions seat1 at (@rel_x, @rel_y) and injects wheel scroll
 * events (with axis_source + value120/discrete + axis) inside one frame.
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_pointer_scroll_at (MetaAiSeatManager  *manager,
                                               uint64_t            window_id,
                                               double              rel_x,
                                               double              rel_y,
                                               double              dx,
                                               double              dy,
                                               GError            **error)
{
  MetaWindow *window;
  MetaWindow *popup_hit;
  MetaWindow *target_win;
  MetaWaylandSurface *surface;
  MtkRectangle rect;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  meta_window_get_frame_rect (window, &rect);
  {
    double abs_x = (double) rect.x + rel_x;
    double abs_y = (double) rect.y + rel_y;

    manager->last_abs_x = abs_x;
    manager->last_abs_y = abs_y;

    popup_hit = find_popup_hit_for_window (manager, window, abs_x, abs_y);
    target_win = popup_hit ? popup_hit : window;
    surface = meta_window_get_wayland_surface (target_win);
    arm_pointer_motion_guard (manager, window_id, AI_POINTER_MOTION_GUARD_US);

    if (surface && manager->ai_seat)
      {
        float sx = (float) rel_x;
        float sy = (float) rel_y;
        meta_wayland_surface_get_relative_coordinates (surface,
                                                       (float) abs_x,
                                                       (float) abs_y,
                                                       &sx, &sy);
        meta_ai_wayland_seat_pointer_scroll_at (manager->ai_seat, surface,
                                                (double) sx, (double) sy,
                                                dx, dy);
      }

    g_signal_emit (manager, signals[SIGNAL_AI_CURSOR_MOVED], 0,
                   window_id, abs_x, abs_y, TRUE);
  }
  return TRUE;
}

/**
 * meta_ai_seat_manager_inject_pointer_scroll:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @dx: horizontal wheel notches (+right / -left)
 * @dy: vertical wheel notches (+down / -up)
 * @error: return location for a #GError
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_pointer_scroll (MetaAiSeatManager  *manager,
                                            uint64_t            window_id,
                                            double              dx,
                                            double              dy,
                                            GError            **error)
{
  MetaWindow *window;
  MetaWindow *popup_hit;
  MetaWindow *target_win;
  MetaWaylandSurface *surface;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  popup_hit = find_popup_hit_for_window (manager, window,
                                         manager->last_abs_x,
                                         manager->last_abs_y);
  target_win = popup_hit ? popup_hit : window;
  surface = meta_window_get_wayland_surface (target_win);
  arm_pointer_motion_guard (manager, window_id, AI_POINTER_MOTION_GUARD_US);
  if (surface && manager->ai_seat)
    meta_ai_wayland_seat_pointer_scroll (manager->ai_seat, surface, dx, dy);

  return TRUE;
}

/**
 * meta_ai_seat_manager_inject_key_event:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @keyval: XKB keysym/keyval
 * @pressed: %TRUE for press, %FALSE for release
 * @error: return location for a #GError
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_inject_key_event (MetaAiSeatManager  *manager,
                                       uint64_t            window_id,
                                       uint32_t            keyval,
                                       gboolean            pressed,
                                       GError            **error)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  surface = meta_window_get_wayland_surface (window);
  if (surface && manager->ai_seat)
    meta_ai_wayland_seat_key_event (manager->ai_seat, surface, keyval, pressed);

  return TRUE;
}

/**
 * meta_ai_seat_manager_commit_text:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @utf8_text: committed UTF-8 string to inject via zwp_text_input_v3
 * @error: return location for a #GError
 *
 * Returns: %TRUE on success.
 */
gboolean
meta_ai_seat_manager_commit_text (MetaAiSeatManager  *manager,
                                  uint64_t            window_id,
                                  const char         *utf8_text,
                                  GError            **error)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;
  MetaWaylandCompositor *compositor;
  MetaWaylandTextInput *ai_ti = NULL;
  MetaWaylandTextInput *seat0_ti = NULL;
  g_autoptr (GError) local_err = NULL;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);
  g_return_val_if_fail (utf8_text != NULL, FALSE);

  window = validate_ai_input_target (manager, window_id, error);
  if (!window)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  surface = meta_window_get_wayland_surface (window);
  compositor = get_wayland_compositor (manager);
  if (!surface || !compositor)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_UNSUPPORTED,
                   "Window does not have an active Wayland surface");
      return FALSE;
    }

  if (manager->ai_seat)
    ai_ti = meta_ai_wayland_seat_get_text_input (manager->ai_seat);
  if (compositor->seat)
    seat0_ti = compositor->seat->text_input;

  /* 1. Try seat1 zwp_text_input_v3 first */
  if (ai_ti)
    {
      if (meta_wayland_text_input_ai_commit_text (ai_ti, surface, utf8_text, &local_err))
        {
          wl_display_flush_clients (compositor->wayland_display);
          return TRUE;
        }
      if (g_error_matches (local_err, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED))
        {
          g_propagate_error (error, g_steal_pointer (&local_err));
          return FALSE;
        }
      g_clear_error (&local_err);
    }

  /* 2. Fall back to seat0 zwp_text_input_v3 (also enforces SENSITIVE_DATA/PASSWORD block) */
  if (seat0_ti)
    {
      if (meta_wayland_text_input_ai_commit_text (seat0_ti, surface, utf8_text, &local_err))
        {
          wl_display_flush_clients (compositor->wayland_display);
          return TRUE;
        }
      if (g_error_matches (local_err, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED))
        {
          g_propagate_error (error, g_steal_pointer (&local_err));
          return FALSE;
        }
      g_clear_error (&local_err);
    }

  /* 3. Client does not bind/enable zwp_text_input_v3 (e.g. XWayland/Electron/terminal):
   * fall back to seat1 keyval injection ONLY when every character maps to an XKB keycode
   * (safe because sensitive/password check above already ran).
   */
  if (manager->ai_seat &&
      meta_ai_wayland_seat_type_utf8_fallback (manager->ai_seat, surface, utf8_text))
    return TRUE;

  g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_UNSUPPORTED,
               "ERR_UNSUPPORTED_TEXT_FALLBACK: client does not support text-input-v3 for non-ASCII characters");
  return FALSE;
}

/**
 * meta_ai_seat_manager_set_clipboard:
 * @manager: a #MetaAiSeatManager
 * @mime: MIME type
 * @data: payload bytes
 *
 * Stores data in seat1's isolated clipboard without touching seat0.
 */
void
meta_ai_seat_manager_set_clipboard (MetaAiSeatManager *manager,
                                    const char        *mime,
                                    GBytes            *data)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));
  g_return_if_fail (mime != NULL);

  if (!data)
    {
      g_hash_table_remove (manager->clipboard, mime);
      manager->clipboard_serial++;
      return;
    }

  g_hash_table_replace (manager->clipboard, g_strdup (mime), g_bytes_ref (data));
  manager->clipboard_serial++;
}

/**
 * meta_ai_seat_manager_get_clipboard:
 * @manager: a #MetaAiSeatManager
 * @mime: MIME type
 *
 * Returns: (nullable) (transfer full): #GBytes stored in seat1's clipboard.
 */
GBytes *
meta_ai_seat_manager_get_clipboard (MetaAiSeatManager *manager,
                                    const char        *mime)
{
  GBytes *bytes;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), NULL);
  g_return_val_if_fail (mime != NULL, NULL);

  bytes = g_hash_table_lookup (manager->clipboard, mime);
  return bytes ? g_bytes_ref (bytes) : NULL;
}

/**
 * meta_ai_seat_manager_sync_clipboard_to_window:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID (0 to use current AI focus window)
 *
 * Delivers a fresh Wayland clipboard offer to the target window's client
 * without altering seat0's keyboard or data-device focus.
 *
 * Returns: %TRUE if an offer was synced.
 */
gboolean
meta_ai_seat_manager_sync_clipboard_to_window (MetaAiSeatManager *manager,
                                               uint64_t           window_id)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;
  GBytes *payload;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  if (window_id != 0)
    window = find_window_by_id (manager, window_id);
  else
    window = manager->ai_focus_window;

  if (!window ||
      meta_window_get_ai_owner (window) == META_AI_OWNER_USER ||
      is_protected_or_denied_window (manager, window) ||
      meta_window_get_client_type (window) == META_WINDOW_CLIENT_TYPE_X11)
    return FALSE;

  ensure_ai_wayland_seat (manager);
  surface = meta_window_get_wayland_surface (window);
  if (!surface || !manager->ai_seat)
    return FALSE;

  payload = g_hash_table_lookup (manager->clipboard, "text/plain;charset=utf-8");
  if (!payload)
    payload = g_hash_table_lookup (manager->clipboard, "text/plain");
  if (!payload)
    payload = g_hash_table_lookup (manager->clipboard, "UTF8_STRING");

  return meta_ai_wayland_seat_send_clipboard_bytes (manager->ai_seat, surface, payload);
}

/**
 * meta_ai_seat_manager_restore_client_clipboard:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 *
 * Restores seat0's normal Wayland clipboard offer to a focused OWNER_SHARED
 * Wayland client after an isolated seat1 paste completes (SEC-19).
 */
void
meta_ai_seat_manager_restore_client_clipboard (MetaAiSeatManager *manager,
                                               uint64_t           window_id)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;

  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  window = find_window_by_id (manager, window_id);
  if (!window ||
      meta_window_get_client_type (window) == META_WINDOW_CLIENT_TYPE_X11 ||
      !manager->ai_seat)
    return;

  surface = meta_window_get_wayland_surface (window);
  if (!surface)
    return;

  meta_ai_wayland_seat_restore_seat0_clipboard_offer (manager->ai_seat, surface);
}

/**
 * meta_ai_seat_manager_get_clipboard_serial:
 * @manager: a #MetaAiSeatManager
 *
 * Returns: monotonic serial incremented whenever seat1's clipboard changes.
 */
uint64_t
meta_ai_seat_manager_get_clipboard_serial (MetaAiSeatManager *manager)
{
  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), 0);
  return manager->clipboard_serial;
}

static gboolean
on_clipboard_capture_timeout (gpointer user_data)
{
  MetaAiSeatManager *manager = META_AI_SEAT_MANAGER (user_data);

  manager->capture_clipboard_timeout_id = 0;
  manager->capture_clipboard_client = NULL;
  return G_SOURCE_REMOVE;
}

/**
 * meta_ai_seat_manager_begin_clipboard_capture:
 * @manager: a #MetaAiSeatManager
 * @window_id: target Wayland window ID
 *
 * Arms one-shot interception of the target Wayland client's next
 * `wl_data_device.set_selection` into seat1's clipboard without touching
 * seat0's MetaSelection / St.Clipboard (SEC-19).
 *
 * Returns: %TRUE if armed for a native Wayland window, %FALSE for XWayland/invalid.
 */
gboolean
meta_ai_seat_manager_begin_clipboard_capture (MetaAiSeatManager *manager,
                                              uint64_t           window_id)
{
  MetaWindow *window;
  MetaWaylandSurface *surface;
  struct wl_client *client;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), FALSE);

  meta_ai_seat_manager_end_clipboard_capture (manager);

  if (manager->seat_locked)
    return FALSE;

  window = find_window_by_id (manager, window_id);
  if (!window ||
      meta_window_get_ai_owner (window) == META_AI_OWNER_USER ||
      meta_window_is_ai_paused_by_user (window) ||
      is_protected_or_denied_window (manager, window) ||
      meta_window_get_client_type (window) == META_WINDOW_CLIENT_TYPE_X11)
    return FALSE;

  surface = meta_window_get_wayland_surface (window);
  if (!surface || !surface->resource)
    return FALSE;

  client = wl_resource_get_client (surface->resource);
  if (!client)
    return FALSE;

  manager->capture_clipboard_client = client;
  manager->capture_clipboard_timeout_id =
    g_timeout_add (800, on_clipboard_capture_timeout, manager);
  return TRUE;
}

/**
 * meta_ai_seat_manager_end_clipboard_capture:
 * @manager: a #MetaAiSeatManager
 */
void
meta_ai_seat_manager_end_clipboard_capture (MetaAiSeatManager *manager)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  manager->capture_clipboard_client = NULL;
  if (manager->capture_clipboard_timeout_id != 0)
    {
      g_source_remove (manager->capture_clipboard_timeout_id);
      manager->capture_clipboard_timeout_id = 0;
    }
}

typedef struct _AiClipboardSpliceCtx
{
  GWeakRef manager_ref;
  GInputStream *in_stream;
} AiClipboardSpliceCtx;

static void
ai_clipboard_splice_done_cb (GObject      *source_object,
                             GAsyncResult *res,
                             gpointer      user_data)
{
  GMemoryOutputStream *mem_out = G_MEMORY_OUTPUT_STREAM (source_object);
  AiClipboardSpliceCtx *ctx = user_data;
  g_autoptr (MetaAiSeatManager) manager = g_weak_ref_get (&ctx->manager_ref);
  gssize n_written;

  n_written = g_output_stream_splice_finish (G_OUTPUT_STREAM (mem_out), res, NULL);
  g_output_stream_close (G_OUTPUT_STREAM (mem_out), NULL, NULL);

  if (manager && n_written >= 0)
    {
      g_autoptr (GBytes) bytes = g_memory_output_stream_steal_as_bytes (mem_out);
      /* Cap captured clipboard payload at 16 MiB */
      if (g_bytes_get_size (bytes) > (16 * 1024 * 1024))
        {
          g_autoptr (GBytes) sub = g_bytes_new_from_bytes (bytes, 0, 16 * 1024 * 1024);
          meta_ai_seat_manager_set_clipboard (manager, "text/plain;charset=utf-8", sub);
        }
      else
        {
          meta_ai_seat_manager_set_clipboard (manager, "text/plain;charset=utf-8", bytes);
        }
    }

  g_weak_ref_clear (&ctx->manager_ref);
  g_clear_object (&ctx->in_stream);
  g_object_unref (mem_out);
  g_free (ctx);
}

gboolean
meta_ai_seat_manager_try_intercept_selection (MetaAiSeatManager     *manager,
                                              struct wl_client      *client,
                                              MetaWaylandDataSource *source)
{
  static const char * const preferred_mimes[] = {
    "text/plain;charset=utf-8",
    "UTF8_STRING",
    "text/plain",
    "STRING",
    "TEXT",
  };
  const char *chosen_mime = NULL;
  int pipe_fds[2] = { -1, -1 };
  GOutputStream *mem_out;
  AiClipboardSpliceCtx *ctx;

  if (!manager || !client || client != manager->capture_clipboard_client)
    return FALSE;

  meta_ai_seat_manager_end_clipboard_capture (manager);

  if (!source)
    {
      g_autoptr (GBytes) empty = g_bytes_new_static ("", 0);
      meta_ai_seat_manager_set_clipboard (manager, "text/plain;charset=utf-8", empty);
      return TRUE;
    }

  for (size_t i = 0; i < G_N_ELEMENTS (preferred_mimes); i++)
    {
      if (meta_wayland_data_source_has_mime_type (source, preferred_mimes[i]))
        {
          chosen_mime = preferred_mimes[i];
          break;
        }
    }

  if (!chosen_mime)
    {
      g_autoptr (GBytes) empty = g_bytes_new_static ("", 0);
      meta_ai_seat_manager_set_clipboard (manager, "text/plain;charset=utf-8", empty);
      return TRUE;
    }

  if (!g_unix_open_pipe (pipe_fds, O_CLOEXEC, NULL))
    return TRUE;

  meta_wayland_data_source_send (source, chosen_mime, pipe_fds[1]);
  close (pipe_fds[1]);

  ctx = g_new0 (AiClipboardSpliceCtx, 1);
  g_weak_ref_init (&ctx->manager_ref, manager);
  ctx->in_stream = g_unix_input_stream_new (pipe_fds[0], TRUE);
  mem_out = g_memory_output_stream_new_resizable ();

  g_output_stream_splice_async (mem_out,
                                ctx->in_stream,
                                G_OUTPUT_STREAM_SPLICE_CLOSE_SOURCE,
                                G_PRIORITY_DEFAULT,
                                NULL,
                                ai_clipboard_splice_done_cb,
                                ctx);
  return TRUE;
}

/**
 * meta_ai_seat_manager_capture_window_memfd:
 * @manager: a #MetaAiSeatManager
 * @window_id: target window ID
 * @crop: (nullable): optional crop rectangle in window-relative coordinates
 * @width: (out): captured width in pixels
 * @height: (out): captured height in pixels
 * @stride: (out): row stride in bytes (width * 4)
 * @error: return location for a #GError
 *
 * Captures the window RGBA pixels into an anonymous memfd for zero-copy transfer.
 *
 * Returns: file descriptor (>= 0) on success, or -1 on error.
 */
static cairo_surface_t *
scale_cairo_surface_to_size (cairo_surface_t *src,
                             int              target_w,
                             int              target_h)
{
  cairo_surface_t *scaled;
  cairo_t *cr;
  int sw, sh;

  if (!src || target_w <= 0 || target_h <= 0)
    return src;

  sw = cairo_image_surface_get_width (src);
  sh = cairo_image_surface_get_height (src);
  if (sw <= 0 || sh <= 0 || (sw == target_w && sh == target_h))
    return src;

  scaled = cairo_image_surface_create (CAIRO_FORMAT_ARGB32, target_w, target_h);
  if (cairo_surface_status (scaled) != CAIRO_STATUS_SUCCESS)
    {
      cairo_surface_destroy (scaled);
      return src;
    }

  cr = cairo_create (scaled);
  cairo_scale (cr, (double) target_w / (double) sw, (double) target_h / (double) sh);
  cairo_set_source_surface (cr, src, 0.0, 0.0);
  cairo_pattern_set_filter (cairo_get_source (cr), CAIRO_FILTER_GOOD);
  cairo_paint (cr);
  cairo_destroy (cr);
  cairo_surface_flush (scaled);
  cairo_surface_destroy (src);
  return scaled;
}

int
meta_ai_seat_manager_capture_window_memfd (MetaAiSeatManager  *manager,
                                           uint64_t            window_id,
                                           MtkRectangle       *crop,
                                           uint32_t           *width,
                                           uint32_t           *height,
                                           uint32_t           *stride,
                                           GError            **error)
{
  MetaWindow *window;
  MetaAiOwner owner;
  GObject *actor_obj;
  cairo_surface_t *cairo_surf;
  int w, h, src_stride;
  uint32_t dst_stride;
  size_t total_bytes;
  int fd;
  uint8_t *dst;
  const uint8_t *src;
  gboolean has_crop = (crop != NULL && crop->width > 0 && crop->height > 0);
  double out_scale_x = 1.0;
  double out_scale_y = 1.0;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), -1);

  window = find_window_by_id (manager, window_id);
  if (!window)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_NOT_FOUND,
                   "Window %" G_GUINT64_FORMAT " not found", window_id);
      return -1;
    }

  if (is_protected_or_denied_window (manager, window))
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: protected or policy-denied window cannot be captured");
      return -1;
    }

  owner = meta_window_get_ai_owner (window);
  if (owner == META_AI_OWNER_USER &&
      !meta_window_get_ai_readable (window) &&
      !manager->read_scope_all)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_PERMISSION_DENIED,
                   "ERR_PERMISSION_DENIED: window is not readable by AI");
      return -1;
    }

  actor_obj = meta_window_get_compositor_private (window);
  if (!actor_obj || !META_IS_WINDOW_ACTOR (actor_obj))
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_NOT_FOUND,
                   "Window actor unavailable");
      return -1;
    }

  MtkRectangle frame_rect, buf_rect, clip_rect;
  MtkRectangle *effective_clip = NULL;

  meta_window_get_frame_rect (window, &frame_rect);
  meta_window_get_buffer_rect (window, &buf_rect);

  if (frame_rect.width > 0 && frame_rect.height > 0)
    {
      clip_rect.x = MAX (0, frame_rect.x - buf_rect.x);
      clip_rect.y = MAX (0, frame_rect.y - buf_rect.y);
      clip_rect.width = frame_rect.width;
      clip_rect.height = frame_rect.height;

      if (has_crop)
        {
          int cx = CLAMP (crop->x, 0, MAX (0, frame_rect.width - 1));
          int cy = CLAMP (crop->y, 0, MAX (0, frame_rect.height - 1));
          clip_rect.x += cx;
          clip_rect.y += cy;
          clip_rect.width = MIN (crop->width, MAX (1, frame_rect.width - cx));
          clip_rect.height = MIN (crop->height, MAX (1, frame_rect.height - cy));
        }

      if (buf_rect.width > 0 && buf_rect.height > 0)
        {
          clip_rect.width = MIN (clip_rect.width, MAX (1, buf_rect.width - clip_rect.x));
          clip_rect.height = MIN (clip_rect.height, MAX (1, buf_rect.height - clip_rect.y));
        }
      effective_clip = &clip_rect;
    }
  else
    {
      effective_clip = crop;
    }

  cairo_surf = meta_window_actor_get_image (META_WINDOW_ACTOR (actor_obj), effective_clip);
  if (!cairo_surf)
    {
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_UNSUPPORTED,
                   "Failed to capture window image");
      return -1;
    }

  cairo_surface_flush (cairo_surf);
  w = cairo_image_surface_get_width (cairo_surf);
  h = cairo_image_surface_get_height (cairo_surf);

  /* Normalize full-window captures to logical frame coordinates (1 px == 1 logical unit)
   * so pointer injection, SoM boxes, and popup compositing stay aligned on HiDPI / fractional
   * scales. Keep native physical resolution for explicit zoom crops (`has_crop`).
   */
  if (!has_crop && effective_clip && effective_clip->width > 0 && effective_clip->height > 0)
    {
      if (w != effective_clip->width || h != effective_clip->height)
        {
          cairo_surf = scale_cairo_surface_to_size (cairo_surf,
                                                    effective_clip->width,
                                                    effective_clip->height);
          w = cairo_image_surface_get_width (cairo_surf);
          h = cairo_image_surface_get_height (cairo_surf);
        }
      out_scale_x = 1.0;
      out_scale_y = 1.0;
    }
  else if (effective_clip && effective_clip->width > 0 && effective_clip->height > 0)
    {
      out_scale_x = (double) w / (double) effective_clip->width;
      out_scale_y = (double) h / (double) effective_clip->height;
    }

  src_stride = cairo_image_surface_get_stride (cairo_surf);
  src = cairo_image_surface_get_data (cairo_surf);

  if (w <= 0 || h <= 0 || w > 16384 || h > 16384 || !src)
    {
      cairo_surface_destroy (cairo_surf);
      g_set_error (error, META_AI_SEAT_ERROR, META_AI_SEAT_ERROR_UNSUPPORTED,
                   "Captured surface is empty or exceeds size bounds");
      return -1;
    }

  dst_stride = (uint32_t) w * 4;
  total_bytes = (size_t) dst_stride * (size_t) h;

  fd = memfd_create ("muta-capture", MFD_CLOEXEC);
  if (fd < 0)
    {
      int saved = errno;
      cairo_surface_destroy (cairo_surf);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved),
                   "memfd_create failed: %s", g_strerror (saved));
      return -1;
    }

  if (ftruncate (fd, (off_t) total_bytes) < 0)
    {
      int saved = errno;
      close (fd);
      cairo_surface_destroy (cairo_surf);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved),
                   "ftruncate failed: %s", g_strerror (saved));
      return -1;
    }

  dst = mmap (NULL, total_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  if (dst == MAP_FAILED)
    {
      int saved = errno;
      close (fd);
      cairo_surface_destroy (cairo_surf);
      g_set_error (error, G_IO_ERROR, g_io_error_from_errno (saved),
                   "mmap failed: %s", g_strerror (saved));
      return -1;
    }

  /* Convert Cairo ARGB32 (BGRA bytes on little-endian) to tightly packed RGBA */
  for (int y = 0; y < h; y++)
    {
      const uint8_t *srow = src + (size_t) y * (size_t) src_stride;
      uint8_t *drow = dst + (size_t) y * (size_t) dst_stride;
      for (int x = 0; x < w; x++)
        {
          drow[x * 4 + 0] = srow[x * 4 + 2]; /* R */
          drow[x * 4 + 1] = srow[x * 4 + 1]; /* G */
          drow[x * 4 + 2] = srow[x * 4 + 0]; /* B */
          drow[x * 4 + 3] = srow[x * 4 + 3]; /* A */
        }
    }

  /* Composite mapped transient/popup children (e.g. GTK4 right-click context menus)
   * onto the captured frame so desktop_capture_window shows open menus directly.
   */
  if (manager->display && frame_rect.width > 0 && frame_rect.height > 0)
    {
      int crop_ox = has_crop
        ? CLAMP (crop->x, 0, MAX (0, frame_rect.width - 1))
        : 0;
      int crop_oy = has_crop
        ? CLAMP (crop->y, 0, MAX (0, frame_rect.height - 1))
        : 0;
      g_autoptr (GList) all = meta_display_list_all_windows (manager->display);

      for (GList *l = all; l; l = l->next)
        {
          MetaWindow *child = l->data;
          GObject *child_actor_obj;
          MtkRectangle child_frame, child_buf, child_clip;
          cairo_surface_t *child_surf;
          int cw, ch, cstride, target_cw, target_ch;
          const uint8_t *csrc;
          int off_x, off_y;

          if (child == window || !is_transient_descendant_of (child, window))
            continue;
          if (is_protected_or_denied_window (manager, child))
            continue;
          child_actor_obj = meta_window_get_compositor_private (child);
          if (!child_actor_obj || !META_IS_WINDOW_ACTOR (child_actor_obj))
            continue;

          meta_window_get_frame_rect (child, &child_frame);
          meta_window_get_buffer_rect (child, &child_buf);
          if (child_frame.width <= 0 || child_frame.height <= 0)
            continue;

          child_clip.x = MAX (0, child_frame.x - child_buf.x);
          child_clip.y = MAX (0, child_frame.y - child_buf.y);
          child_clip.width = child_frame.width;
          child_clip.height = child_frame.height;
          if (child_buf.width > 0 && child_buf.height > 0)
            {
              child_clip.width = MIN (child_clip.width, MAX (1, child_buf.width - child_clip.x));
              child_clip.height = MIN (child_clip.height, MAX (1, child_buf.height - child_clip.y));
            }

          child_surf = meta_window_actor_get_image (META_WINDOW_ACTOR (child_actor_obj),
                                                    &child_clip);
          if (!child_surf)
            continue;

          cairo_surface_flush (child_surf);
          target_cw = MAX (1, (int) lround ((double) child_clip.width * out_scale_x));
          target_ch = MAX (1, (int) lround ((double) child_clip.height * out_scale_y));
          child_surf = scale_cairo_surface_to_size (child_surf, target_cw, target_ch);

          cw = cairo_image_surface_get_width (child_surf);
          ch = cairo_image_surface_get_height (child_surf);
          cstride = cairo_image_surface_get_stride (child_surf);
          csrc = cairo_image_surface_get_data (child_surf);

          off_x = (int) lround ((double) ((child_frame.x - frame_rect.x) - crop_ox) * out_scale_x);
          off_y = (int) lround ((double) ((child_frame.y - frame_rect.y) - crop_oy) * out_scale_y);

          if (csrc && cw > 0 && ch > 0)
            {
              for (int cy = 0; cy < ch; cy++)
                {
                  int dy = off_y + cy;
                  if (dy < 0 || dy >= h)
                    continue;
                  const uint8_t *crow = csrc + (size_t) cy * (size_t) cstride;
                  uint8_t *drow = dst + (size_t) dy * (size_t) dst_stride;
                  for (int cx = 0; cx < cw; cx++)
                    {
                      int dx = off_x + cx;
                      if (dx < 0 || dx >= w)
                        continue;
                      /* Cairo ARGB32 is premultiplied BGRA on little-endian */
                      uint8_t sb = crow[cx * 4 + 0];
                      uint8_t sg = crow[cx * 4 + 1];
                      uint8_t sr = crow[cx * 4 + 2];
                      uint8_t sa = crow[cx * 4 + 3];
                      if (sa == 0)
                        continue;
                      if (sa == 255)
                        {
                          drow[dx * 4 + 0] = sr;
                          drow[dx * 4 + 1] = sg;
                          drow[dx * 4 + 2] = sb;
                          drow[dx * 4 + 3] = 255;
                        }
                      else
                        {
                          uint32_t inv_a = 255 - sa;
                          drow[dx * 4 + 0] = (uint8_t) MIN (255, sr + (drow[dx * 4 + 0] * inv_a) / 255);
                          drow[dx * 4 + 1] = (uint8_t) MIN (255, sg + (drow[dx * 4 + 1] * inv_a) / 255);
                          drow[dx * 4 + 2] = (uint8_t) MIN (255, sb + (drow[dx * 4 + 2] * inv_a) / 255);
                          drow[dx * 4 + 3] = (uint8_t) MIN (255, sa + (drow[dx * 4 + 3] * inv_a) / 255);
                        }
                    }
                }
            }

          cairo_surface_destroy (child_surf);
        }
    }

  munmap (dst, total_bytes);
  cairo_surface_destroy (cairo_surf);
  lseek (fd, 0, SEEK_SET);

  if (width)
    *width = (uint32_t) w;
  if (height)
    *height = (uint32_t) h;
  if (stride)
    *stride = dst_stride;

  return fd;
}

/**
 * meta_ai_seat_manager_lookup_window_by_wayland_handle:
 * @manager: a #MetaAiSeatManager
 * @handle: xdg_foreign exported toplevel handle (without "wayland:" prefix)
 *
 * Resolves a Wayland xdg_foreign handle (used by xdg-desktop-portal parent_window)
 * to its MetaWindow ID, or 0 if not found.
 *
 * Returns: window ID or 0.
 */
uint64_t
meta_ai_seat_manager_lookup_window_by_wayland_handle (MetaAiSeatManager *manager,
                                                      const char        *handle)
{
  MetaWaylandCompositor *compositor;
  MetaWaylandSurface *surface;
  MetaWindow *window;

  g_return_val_if_fail (META_IS_AI_SEAT_MANAGER (manager), 0);

  if (!handle || handle[0] == '\0')
    return 0;

  compositor = get_wayland_compositor (manager);
  if (!compositor || !compositor->foreign)
    return 0;

  surface = meta_wayland_xdg_foreign_lookup_surface (compositor->foreign, handle);
  if (!surface)
    return 0;

  window = meta_wayland_surface_get_window (surface);
  return window ? meta_window_get_id (window) : 0;
}

/**
 * meta_ai_seat_manager_emergency_reset_seat:
 * @manager: a #MetaAiSeatManager
 *
 * Immediately releases all held seat1 keys/buttons/focus and locks seat1.
 */
void
meta_ai_seat_manager_emergency_reset_seat (MetaAiSeatManager *manager)
{
  g_return_if_fail (META_IS_AI_SEAT_MANAGER (manager));

  manager->seat_locked = TRUE;
  manager->xwayland_paused = TRUE;
  manager->last_seat1_pid = 0;
  meta_ai_seat_manager_end_clipboard_capture (manager);
  clear_pointer_motion_guard (manager);

  if (manager->ai_seat)
    meta_ai_wayland_seat_release_all (manager->ai_seat);

  set_ai_focus_window (manager, NULL);

  /* Pause BOTH OWNER_AI and OWNER_SHARED windows individually so resuming one
   * window never silently unlocks other AI-owned windows.
   */
  if (manager->display)
    {
      g_autoptr (GList) all = meta_display_list_all_windows (manager->display);
      for (GList *l = all; l; l = l->next)
        {
          MetaWindow *w = l->data;
          MetaAiOwner ow = meta_window_get_ai_owner (w);
          if (ow == META_AI_OWNER_SHARED || ow == META_AI_OWNER_AI)
            {
              meta_window_set_ai_state_internal (w,
                                                 ow,
                                                 meta_window_get_ai_readable (w),
                                                 TRUE,
                                                 meta_window_get_ai_shared_mode (w));
            }
        }
    }

  g_signal_emit (manager, signals[SIGNAL_AI_CURSOR_MOVED], 0,
                 (uint64_t) 0, 0.0, 0.0, FALSE);
}

gboolean
meta_ai_seat_manager_filter_user_event (MetaAiSeatManager  *manager,
                                        MetaWaylandSurface *surface,
                                        const ClutterEvent *event)
{
  MetaWindow *window;
  MetaAiOwner owner;
  ClutterEventType ev_type;

  if (!manager || !surface)
    return FALSE;

  window = meta_wayland_surface_get_window (surface);
  if (!window)
    return FALSE;

  owner = meta_window_get_ai_owner (window);
  ev_type = clutter_event_type (event);

  if (ev_type == CLUTTER_BUTTON_PRESS ||
      ev_type == CLUTTER_KEY_PRESS ||
      ev_type == CLUTTER_TOUCH_BEGIN)
    {
      pid_t wpid = meta_window_get_pid (window);
      if (wpid > 0)
        {
          manager->last_seat0_pid = wpid;
          manager->last_seat0_us = g_get_monotonic_time ();
        }
    }

  if (owner == META_AI_OWNER_USER)
    {
      /* While Boost mode is active, human input into ANY window (even a protected
       * OWNER_USER window) notifies Layer 2 to pause Boost globally and reset the
       * inactivity auto-resume countdown.
       */
      if (manager->boost_active &&
          (ev_type == CLUTTER_BUTTON_PRESS ||
           ev_type == CLUTTER_KEY_PRESS ||
           ev_type == CLUTTER_SCROLL ||
           ev_type == CLUTTER_TOUCH_BEGIN ||
           ev_type == CLUTTER_IM_COMMIT ||
           ev_type == CLUTTER_IM_PREEDIT))
        {
          int64_t now = g_get_monotonic_time ();
          uint64_t wid = meta_window_get_id (window);
          if (wid != manager->last_intervened_window_id ||
              now - manager->last_intervened_us >= 250000)
            {
              manager->last_intervened_us = now;
              manager->last_intervened_window_id = wid;
              g_signal_emit (manager, signals[SIGNAL_USER_INTERVENED], 0, wid);
            }
        }
      return FALSE;
    }

  if (owner == META_AI_OWNER_AI)
    {
      /* Block ALL seat0 client-area input (including pointer hover/motion) on OWNER_AI
       * windows so human hover tooltips, clicks, keys, or IME never interfere with AI.
       * Safe WM actions (raise, move, minimize, WM menu) run before Wayland seat routing.
       */
      switch (ev_type)
        {
        case CLUTTER_MOTION:
        case CLUTTER_ENTER:
        case CLUTTER_LEAVE:
        case CLUTTER_BUTTON_PRESS:
        case CLUTTER_BUTTON_RELEASE:
        case CLUTTER_KEY_PRESS:
        case CLUTTER_KEY_RELEASE:
        case CLUTTER_SCROLL:
        case CLUTTER_TOUCHPAD_SWIPE:
        case CLUTTER_TOUCHPAD_PINCH:
        case CLUTTER_TOUCHPAD_HOLD:
        case CLUTTER_TOUCH_BEGIN:
        case CLUTTER_TOUCH_UPDATE:
        case CLUTTER_TOUCH_END:
        case CLUTTER_IM_COMMIT:
        case CLUTTER_IM_DELETE:
        case CLUTTER_IM_PREEDIT:
          return TRUE;
        default:
          return FALSE;
        }
    }

  if (owner == META_AI_OWNER_SHARED &&
      meta_window_get_ai_shared_mode (window) == META_AI_SHARED_MODE_MEDIATED)
    {
      /* Preempt AI immediately on human input into OWNER_SHARED (MEDIATED),
       * and keep resetting Layer 2's inactivity auto-resume timer while the
       * user continues typing or clicking in the paused shared window.
       */
      switch (ev_type)
        {
        case CLUTTER_MOTION:
          if (!meta_window_is_ai_paused_by_user (window))
            {
              uint64_t wid = meta_window_get_id (window);
              gboolean same_win =
                (manager->pointer_guard_window_id == wid) ||
                (manager->ai_focus_window == window) ||
                (manager->ai_focus_window != NULL &&
                 is_transient_descendant_of (window, manager->ai_focus_window));
              gboolean active_guard =
                (manager->ai_seat &&
                 meta_ai_wayland_seat_has_pressed_buttons (manager->ai_seat)) ||
                (g_get_monotonic_time () < manager->pointer_guard_until_us);
              if (same_win && active_guard)
                return TRUE;
            }
          break;
        case CLUTTER_BUTTON_PRESS:
        case CLUTTER_KEY_PRESS:
        case CLUTTER_SCROLL:
        case CLUTTER_TOUCH_BEGIN:
        case CLUTTER_IM_COMMIT:
        case CLUTTER_IM_PREEDIT:
          {
            int64_t now = g_get_monotonic_time ();
            uint64_t wid = meta_window_get_id (window);

            if (!meta_window_is_ai_paused_by_user (window))
              {
                clear_pointer_motion_guard (manager);
                dismiss_ai_popups_for_window (manager, window);
                if (manager->ai_seat)
                  meta_ai_wayland_seat_release_all (manager->ai_seat);
                meta_window_set_ai_state_internal (window,
                                                   META_AI_OWNER_SHARED,
                                                   meta_window_get_ai_readable (window),
                                                   TRUE,
                                                   META_AI_SHARED_MODE_MEDIATED);
                manager->last_intervened_us = now;
                manager->last_intervened_window_id = wid;
                g_signal_emit (manager, signals[SIGNAL_USER_INTERVENED], 0, wid);
              }
            else if (wid != manager->last_intervened_window_id ||
                     now - manager->last_intervened_us >= 250000)
              {
                manager->last_intervened_us = now;
                manager->last_intervened_window_id = wid;
                g_signal_emit (manager, signals[SIGNAL_USER_INTERVENED], 0, wid);
              }
          }
          break;
        default:
          break;
        }
    }

  return FALSE;
}

void
meta_ai_seat_manager_inherit_transient_owner (MetaAiSeatManager *manager,
                                              MetaWindow        *child,
                                              MetaWindow        *parent)
{
  MetaAiOwner parent_owner;

  if (!manager || !child || !parent || is_protected_or_denied_window (manager, child))
    return;

  parent_owner = meta_window_get_ai_owner (parent);
  if ((parent_owner == META_AI_OWNER_AI || parent_owner == META_AI_OWNER_SHARED) &&
      meta_window_get_ai_owner (child) == META_AI_OWNER_USER)
    {
      meta_window_set_ai_state_internal (child,
                                         parent_owner,
                                         meta_window_get_ai_readable (child),
                                         meta_window_is_ai_paused_by_user (parent) || manager->seat_locked,
                                         meta_window_get_ai_shared_mode (parent));
    }
}

void
meta_ai_seat_manager_on_xdg_activation (MetaAiSeatManager *manager,
                                        MetaWindow        *target,
                                        MetaWindow        *source)
{
  MetaAiOwner src_owner;

  if (!manager || !target || !source || target == source)
    return;

  if (manager->inherit_mode <= 0 || is_protected_or_denied_window (manager, target))
    return;

  src_owner = meta_window_get_ai_owner (source);
  if ((src_owner == META_AI_OWNER_AI || src_owner == META_AI_OWNER_SHARED) &&
      meta_window_get_ai_owner (target) == META_AI_OWNER_USER)
    {
      meta_window_set_ai_state_internal (target,
                                         src_owner,
                                         meta_window_get_ai_readable (target),
                                         meta_window_is_ai_paused_by_user (source) || manager->seat_locked,
                                         meta_window_get_ai_shared_mode (source));
    }
}

void
meta_ai_seat_manager_on_window_created (MetaAiSeatManager *manager,
                                        MetaWindow        *window)
{
  if (!manager || !window || is_protected_or_denied_window (manager, window))
    return;

  if (meta_window_get_client_type (window) == META_WINDOW_CLIENT_TYPE_X11 &&
      manager->xwayland_owner != META_AI_OWNER_USER)
    {
      meta_window_set_ai_state_internal (window,
                                         manager->xwayland_owner,
                                         FALSE,
                                         manager->xwayland_paused || manager->seat_locked,
                                         META_AI_SHARED_MODE_MEDIATED);
      return;
    }

  /* Heuristic single-process child attribution (§2.4): active only under `all_ai_spawned`
   * when the same PID received recent seat1 input (<= 3s) without newer seat0 input.
   */
  if (!manager->seat_locked &&
      manager->inherit_mode >= 2 &&
      meta_window_get_ai_owner (window) == META_AI_OWNER_USER &&
      manager->last_seat1_pid > 0 &&
      manager->last_seat1_owner != META_AI_OWNER_USER)
    {
      pid_t wpid = meta_window_get_pid (window);
      int64_t now = g_get_monotonic_time ();
      if (wpid == manager->last_seat1_pid &&
          (now - manager->last_seat1_us) <= 3000000 &&
          !(wpid == manager->last_seat0_pid &&
            manager->last_seat0_us > manager->last_seat1_us))
        {
          gboolean any_pid_paused = FALSE;
          if (manager->display)
            {
              g_autoptr (GList) all = meta_display_list_all_windows (manager->display);
              for (GList *l = all; l; l = l->next)
                {
                  MetaWindow *other = l->data;
                  if (other != window &&
                      meta_window_get_pid (other) == wpid &&
                      meta_window_is_ai_paused_by_user (other))
                    {
                      any_pid_paused = TRUE;
                      break;
                    }
                }
            }
          meta_window_set_ai_state_internal (window,
                                             manager->last_seat1_owner,
                                             FALSE,
                                             any_pid_paused,
                                             META_AI_SHARED_MODE_MEDIATED);
        }
    }
}
