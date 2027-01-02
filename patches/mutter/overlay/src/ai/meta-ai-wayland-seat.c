/*
 * Hybrid Wayland seat1 implementation for Muta AI Desktop.
 *
 * Embeds a full, properly initialized `MetaWaylandSeat` (with native
 * MetaWaylandPointer, MetaWaylandKeyboard, MetaWaylandDataDevice,
 * MetaWaylandDataDevicePrimary, MetaWaylandTextInput, and MetaWaylandTabletSeat)
 * as its first member so EVERY Wayland protocol handler in Mutter operates on
 * seat1 safely with complete isolation from seat0.
 *
 * Hybrid routing:
 * 1. If a client bound `seat1` (`wl_pointer` / `wl_keyboard`), events are
 *    delivered through `ai_seat->base.pointer` / `ai_seat->base.keyboard`.
 * 2. If a client only bound `seat0`, events fall back to per-client virtual
 *    routing on `compositor->seat->pointer` / `compositor->seat->keyboard`.
 */

#include "config.h"

#include "ai/meta-ai-wayland-seat.h"

#include <linux/input-event-codes.h>
#include <math.h>
#include <string.h>
#include <wayland-server.h>
#include <xkbcommon/xkbcommon-keysyms.h>
#include <xkbcommon/xkbcommon.h>

#include "meta/window.h"
#include "wayland/meta-wayland-data-device.h"
#include "wayland/meta-wayland-data-device-primary.h"
#include "wayland/meta-wayland-keyboard.h"
#include "wayland/meta-wayland-pointer.h"
#include "wayland/meta-wayland-private.h"
#include "wayland/meta-wayland-seat.h"
#include "wayland/meta-wayland-surface-private.h"
#include "wayland/meta-wayland-tablet-manager.h"
#include "wayland/meta-wayland-tablet-seat.h"
#include "wayland/meta-wayland-text-input.h"

#define META_AI_WL_SEAT_VERSION 8

struct _MetaAiWaylandSeat
{
  /* MUST be first member: Mutter's Wayland protocol handlers cast
   * wl_resource_get_user_data(seat_resource) to (MetaWaylandSeat *).
   */
  MetaWaylandSeat base;

  MetaWaylandCompositor *compositor;
  struct wl_global *seat_global;

  MetaWaylandSurface *pointer_focus;
  struct wl_listener pointer_focus_destroy;

  MetaWaylandSurface *keyboard_focus;
  struct wl_listener keyboard_focus_destroy;

  double last_x;
  double last_y;

  GArray *pressed_buttons; /* uint32_t Linux button codes */
  GArray *pressed_keys;    /* uint32_t evdev keycodes */
  gboolean tearing_down;
};

static uint32_t
now_ms (void)
{
  return (uint32_t) (g_get_monotonic_time () / 1000);
}

static uint32_t
button_to_linux_code (uint32_t button)
{
  switch (button)
    {
    case 1:
      return BTN_LEFT;
    case 2:
      return BTN_MIDDLE;
    case 3:
      return BTN_RIGHT;
    default:
      return button >= BTN_MOUSE ? button : BTN_LEFT;
    }
}

static void
unbind_resource (struct wl_resource *resource)
{
  wl_list_remove (wl_resource_get_link (resource));
}

static void
ai_seat_get_pointer (struct wl_client   *client,
                     struct wl_resource *resource,
                     uint32_t            id)
{
  MetaWaylandSeat *seat = wl_resource_get_user_data (resource);
  if (!seat || !seat->pointer)
    return;
  meta_wayland_pointer_create_new_resource (seat->pointer, client, resource, id);
}

static void
ai_seat_get_keyboard (struct wl_client   *client,
                      struct wl_resource *resource,
                      uint32_t            id)
{
  MetaWaylandSeat *seat = wl_resource_get_user_data (resource);
  if (!seat || !seat->keyboard)
    return;
  meta_wayland_keyboard_create_new_resource (seat->keyboard, client, resource, id);
}

static void
ai_seat_get_touch (struct wl_client   *client,
                   struct wl_resource *resource,
                   uint32_t            id)
{
  wl_resource_post_error (resource, WL_SEAT_ERROR_MISSING_CAPABILITY,
                          "seat1 does not expose touch capability");
}

static void
ai_seat_release (struct wl_client   *client,
                 struct wl_resource *resource)
{
  wl_resource_destroy (resource);
}

static const struct wl_seat_interface ai_seat_interface = {
  .get_pointer = ai_seat_get_pointer,
  .get_keyboard = ai_seat_get_keyboard,
  .get_touch = ai_seat_get_touch,
  .release = ai_seat_release,
};

static void
bind_ai_seat (struct wl_client *client,
              void             *data,
              uint32_t          version,
              uint32_t          id)
{
  MetaAiWaylandSeat *ai_seat = data;
  struct wl_resource *resource;

  resource = wl_resource_create (client, &wl_seat_interface, version, id);
  wl_resource_set_implementation (resource, &ai_seat_interface, &ai_seat->base, unbind_resource);
  wl_list_insert (&ai_seat->base.base_resource_list, wl_resource_get_link (resource));

  wl_seat_send_capabilities (resource,
                             WL_SEAT_CAPABILITY_POINTER |
                             WL_SEAT_CAPABILITY_KEYBOARD);
  if (version >= WL_SEAT_NAME_SINCE_VERSION)
    wl_seat_send_name (resource, "seat1");
}

static void
on_pointer_focus_destroyed (struct wl_listener *listener,
                            void               *data)
{
  MetaAiWaylandSeat *ai_seat =
    wl_container_of (listener, ai_seat, pointer_focus_destroy);

  ai_seat->pointer_focus = NULL;
  wl_list_init (&ai_seat->pointer_focus_destroy.link);
}

static void
on_keyboard_focus_destroyed (struct wl_listener *listener,
                             void               *data)
{
  MetaAiWaylandSeat *ai_seat =
    wl_container_of (listener, ai_seat, keyboard_focus_destroy);

  ai_seat->keyboard_focus = NULL;
  wl_list_init (&ai_seat->keyboard_focus_destroy.link);
}

/* Hybrid pointer lookup: prefer client's seat1 pointer resources, else seat0 fallback. */
static struct wl_list *
resolve_pointer_resources (MetaAiWaylandSeat *ai_seat,
                           struct wl_client  *client)
{
  if (ai_seat->base.pointer)
    {
      MetaWaylandPointerClient *pc =
        meta_wayland_pointer_get_pointer_client (ai_seat->base.pointer, client);
      if (pc && !wl_list_empty (&pc->pointer_resources))
        return &pc->pointer_resources;
    }

  if (ai_seat->compositor && ai_seat->compositor->seat &&
      ai_seat->compositor->seat->pointer)
    {
      MetaWaylandPointerClient *pc =
        meta_wayland_pointer_get_pointer_client (ai_seat->compositor->seat->pointer,
                                                 client);
      if (pc && !wl_list_empty (&pc->pointer_resources))
        return &pc->pointer_resources;
    }

  return NULL;
}

static void
send_pointer_frame_list (struct wl_list *list)
{
  struct wl_resource *res;

  wl_resource_for_each (res, list)
    {
      if (wl_resource_get_version (res) >= WL_POINTER_FRAME_SINCE_VERSION)
        wl_pointer_send_frame (res);
    }
}

static void
ensure_pointer_focus (MetaAiWaylandSeat  *ai_seat,
                      MetaWaylandSurface *surface,
                      double              rel_x,
                      double              rel_y)
{
  struct wl_display *display = ai_seat->compositor->wayland_display;

  if (ai_seat->pointer_focus == surface)
    return;

  if (ai_seat->pointer_focus && ai_seat->pointer_focus->resource)
    {
      struct wl_client *old_client = wl_resource_get_client (ai_seat->pointer_focus->resource);
      gboolean using_seat0 = TRUE;
      struct wl_list *old_list = NULL;

      if (ai_seat->base.pointer)
        {
          MetaWaylandPointerClient *pc =
            meta_wayland_pointer_get_pointer_client (ai_seat->base.pointer, old_client);
          if (pc && !wl_list_empty (&pc->pointer_resources))
            {
              old_list = &pc->pointer_resources;
              using_seat0 = FALSE;
            }
        }
      if (!old_list)
        old_list = resolve_pointer_resources (ai_seat, old_client);

      /* Never send a bogus seat0 leave while seat0 itself focuses this surface */
      if (old_list &&
          (!using_seat0 ||
           !ai_seat->compositor->seat ||
           !ai_seat->compositor->seat->pointer ||
           meta_wayland_pointer_get_focus_surface (ai_seat->compositor->seat->pointer) != ai_seat->pointer_focus))
        {
          uint32_t serial = wl_display_next_serial (display);
          struct wl_resource *res;
          wl_resource_for_each (res, old_list)
            wl_pointer_send_leave (res, serial, ai_seat->pointer_focus->resource);
          send_pointer_frame_list (old_list);
        }
      wl_list_remove (&ai_seat->pointer_focus_destroy.link);
      wl_list_init (&ai_seat->pointer_focus_destroy.link);
      ai_seat->pointer_focus = NULL;
    }

  if (surface && surface->resource)
    {
      struct wl_client *client = wl_resource_get_client (surface->resource);
      struct wl_list *list = resolve_pointer_resources (ai_seat, client);
      ai_seat->pointer_focus = surface;
      wl_resource_add_destroy_listener (surface->resource, &ai_seat->pointer_focus_destroy);
      if (list)
        {
          uint32_t serial = wl_display_next_serial (display);
          struct wl_resource *res;
          wl_resource_for_each (res, list)
            {
              wl_pointer_send_enter (res, serial, surface->resource,
                                     wl_fixed_from_double (rel_x),
                                     wl_fixed_from_double (rel_y));
            }
          send_pointer_frame_list (list);
        }
    }
}

/* Hybrid keyboard lookup: prefer client's seat1 wl_keyboard, else seat0 fallback. */
static MetaWaylandKeyboard *
resolve_keyboard_for_client (MetaAiWaylandSeat *ai_seat,
                             struct wl_client  *client)
{
  if (ai_seat->base.keyboard &&
      meta_wayland_keyboard_has_client_resources (ai_seat->base.keyboard, client))
    return ai_seat->base.keyboard;

  if (ai_seat->compositor && ai_seat->compositor->seat &&
      ai_seat->compositor->seat->keyboard &&
      meta_wayland_keyboard_has_client_resources (ai_seat->compositor->seat->keyboard, client))
    return ai_seat->compositor->seat->keyboard;

  return NULL;
}

static void
reassert_seat0_focus_if_same (MetaAiWaylandSeat  *ai_seat,
                              MetaWaylandSurface *old_surface)
{
  MetaWaylandSeat *seat0;
  MetaWindow *win;

  if (!ai_seat || ai_seat->tearing_down || !ai_seat->compositor ||
      !old_surface || !old_surface->resource)
    return;

  seat0 = ai_seat->compositor->seat;
  if (!seat0 || !seat0->keyboard)
    return;

  if (meta_wayland_keyboard_get_focus_surface (seat0->keyboard) != old_surface)
    return;

  /* Never re-focus seat0 onto an OWNER_AI window */
  win = meta_wayland_surface_get_window (old_surface);
  if (win && meta_window_get_ai_owner (win) == META_AI_OWNER_AI)
    return;

  /* Re-bounce seat0 keyboard & text-input focus AFTER seat1's wl_keyboard.leave
   * and zwp_text_input_v3.leave so multi-seat toolkits (e.g. GTK4/VTE) receive a
   * fresh focus-in + text-input enter and re-enable IME instead of staying disabled.
   */
  meta_wayland_keyboard_set_focus (seat0->keyboard, NULL);
  meta_wayland_keyboard_set_focus (seat0->keyboard, old_surface);
  if (seat0->text_input)
    {
      meta_wayland_text_input_set_focus (seat0->text_input, NULL);
      meta_wayland_text_input_set_focus (seat0->text_input, old_surface);
    }
}

static void
ensure_keyboard_focus (MetaAiWaylandSeat  *ai_seat,
                       MetaWaylandSurface *surface)
{
  struct wl_display *display = ai_seat->compositor->wayland_display;
  MetaWaylandSurface *old_surface = NULL;
  gboolean sent_leave = FALSE;

  if (ai_seat->keyboard_focus == surface)
    return;

  if (ai_seat->keyboard_focus && ai_seat->keyboard_focus->resource)
    {
      struct wl_client *old_client = wl_resource_get_client (ai_seat->keyboard_focus->resource);
      MetaWaylandKeyboard *old_kb = resolve_keyboard_for_client (ai_seat, old_client);
      gboolean is_seat0_kb =
        (ai_seat->compositor->seat && old_kb == ai_seat->compositor->seat->keyboard);
      old_surface = ai_seat->keyboard_focus;
      if (old_kb &&
          (!is_seat0_kb ||
           meta_wayland_keyboard_get_focus_surface (old_kb) != ai_seat->keyboard_focus))
        {
          uint32_t serial = wl_display_next_serial (display);
          meta_wayland_keyboard_ai_send_leave (old_kb, ai_seat->keyboard_focus, serial);
          sent_leave = TRUE;
        }

      wl_list_remove (&ai_seat->keyboard_focus_destroy.link);
      wl_list_init (&ai_seat->keyboard_focus_destroy.link);
      ai_seat->keyboard_focus = NULL;
    }

  if (surface && surface->resource)
    {
      struct wl_client *client = wl_resource_get_client (surface->resource);
      MetaWaylandKeyboard *kb = resolve_keyboard_for_client (ai_seat, client);
      uint32_t serial = wl_display_next_serial (display);

      ai_seat->keyboard_focus = surface;
      wl_resource_add_destroy_listener (surface->resource, &ai_seat->keyboard_focus_destroy);

      if (kb)
        meta_wayland_keyboard_ai_send_enter (kb, surface, serial);
      if (ai_seat->base.text_input)
        meta_wayland_text_input_set_focus (ai_seat->base.text_input, surface);
      meta_wayland_data_device_set_focus (&ai_seat->base.data_device, surface);
    }
  else
    {
      if (ai_seat->base.text_input)
        meta_wayland_text_input_set_focus (ai_seat->base.text_input, NULL);
      meta_wayland_data_device_set_focus (&ai_seat->base.data_device, NULL);
    }

  if (old_surface && sent_leave)
    reassert_seat0_focus_if_same (ai_seat, old_surface);
}

MetaAiWaylandSeat *
meta_ai_wayland_seat_new (MetaWaylandCompositor *compositor)
{
  MetaAiWaylandSeat *ai_seat;
  MetaWaylandSeat *seat;

  ai_seat = g_new0 (MetaAiWaylandSeat, 1);
  ai_seat->compositor = compositor;

  seat = &ai_seat->base;
  seat->compositor = compositor;
  wl_list_init (&seat->base_resource_list);
  seat->wl_display = compositor ? compositor->wayland_display : NULL;
  if (compositor && compositor->seat)
    seat->clutter_seat = compositor->seat->clutter_seat;

  seat->pointer = g_object_new (META_TYPE_WAYLAND_POINTER, "seat", seat, NULL);
  seat->keyboard = g_object_new (META_TYPE_WAYLAND_KEYBOARD, "seat", seat, NULL);
  seat->touch = g_object_new (META_TYPE_WAYLAND_TOUCH, "seat", seat, NULL);
  seat->text_input = meta_wayland_text_input_new (seat);
  seat->pointer_warp = meta_wayland_pointer_warp_new (seat);
  meta_wayland_data_device_init (&seat->data_device, seat);
  meta_wayland_data_device_primary_init (&seat->primary_data_device, seat);

  meta_wayland_pointer_enable (seat->pointer);
  meta_wayland_keyboard_enable (seat->keyboard);
  seat->capabilities = WL_SEAT_CAPABILITY_POINTER | WL_SEAT_CAPABILITY_KEYBOARD;

  ai_seat->pressed_buttons = g_array_new (FALSE, FALSE, sizeof (uint32_t));
  ai_seat->pressed_keys = g_array_new (FALSE, FALSE, sizeof (uint32_t));

  ai_seat->pointer_focus_destroy.notify = on_pointer_focus_destroyed;
  wl_list_init (&ai_seat->pointer_focus_destroy.link);
  ai_seat->keyboard_focus_destroy.notify = on_keyboard_focus_destroyed;
  wl_list_init (&ai_seat->keyboard_focus_destroy.link);

  if (compositor && compositor->wayland_display)
    {
      ai_seat->seat_global = wl_global_create (compositor->wayland_display,
                                               &wl_seat_interface,
                                               META_AI_WL_SEAT_VERSION,
                                               ai_seat,
                                               bind_ai_seat);
    }

  return ai_seat;
}

void
meta_ai_wayland_seat_free (MetaAiWaylandSeat *ai_seat)
{
  struct wl_resource *res, *tmp;

  if (!ai_seat)
    return;

  ai_seat->tearing_down = TRUE;
  meta_ai_wayland_seat_release_all (ai_seat);

  wl_list_remove (&ai_seat->pointer_focus_destroy.link);
  wl_list_init (&ai_seat->pointer_focus_destroy.link);
  wl_list_remove (&ai_seat->keyboard_focus_destroy.link);
  wl_list_init (&ai_seat->keyboard_focus_destroy.link);

  /* Detach bound wl_seat client resources before freeing ai_seat so client
   * teardown cannot dereference freed base_resource_list memory.
   */
  wl_resource_for_each_safe (res, tmp, &ai_seat->base.base_resource_list)
    {
      wl_list_remove (wl_resource_get_link (res));
      wl_list_init (wl_resource_get_link (res));
      wl_resource_set_user_data (res, NULL);
      wl_resource_set_destructor (res, NULL);
    }

  g_clear_pointer (&ai_seat->seat_global, wl_global_destroy);
  g_clear_pointer (&ai_seat->pressed_buttons, g_array_unref);
  g_clear_pointer (&ai_seat->pressed_keys, g_array_unref);

  if (ai_seat->base.pointer)
    meta_wayland_pointer_disable (ai_seat->base.pointer);
  if (ai_seat->base.keyboard)
    meta_wayland_keyboard_disable (ai_seat->base.keyboard);

  g_clear_object (&ai_seat->base.pointer);
  g_clear_object (&ai_seat->base.keyboard);
  g_clear_object (&ai_seat->base.touch);
  g_clear_pointer (&ai_seat->base.text_input, meta_wayland_text_input_destroy);
  g_clear_pointer (&ai_seat->base.pointer_warp, meta_wayland_pointer_warp_destroy);

  g_free (ai_seat);
}

gboolean
meta_ai_wayland_seat_pointer_move (MetaAiWaylandSeat  *ai_seat,
                                   MetaWaylandSurface *surface,
                                   double              rel_x,
                                   double              rel_y)
{
  struct wl_client *client;
  struct wl_list *list;
  struct wl_resource *res;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  ai_seat->last_x = rel_x;
  ai_seat->last_y = rel_y;
  ensure_pointer_focus (ai_seat, surface, rel_x, rel_y);

  client = wl_resource_get_client (surface->resource);
  list = resolve_pointer_resources (ai_seat, client);
  if (!list)
    return FALSE;

  wl_resource_for_each (res, list)
    {
      wl_pointer_send_motion (res, now_ms (),
                              wl_fixed_from_double (rel_x),
                              wl_fixed_from_double (rel_y));
    }
  send_pointer_frame_list (list);
  wl_display_flush_clients (ai_seat->compositor->wayland_display);
  return TRUE;
}

static void
compute_wheel_axis (double   notches,
                    int32_t *out_discrete,
                    int32_t *out_value120,
                    double  *out_pixels)
{
  double clamped;
  int32_t disc;
  int32_t v120;

  if (notches == 0.0 || !isfinite (notches))
    {
      *out_discrete = 0;
      *out_value120 = 0;
      *out_pixels = 0.0;
      return;
    }

  clamped = CLAMP (notches, -20.0, 20.0);
  disc = (int32_t) llround (clamped);
  if (disc == 0)
    disc = clamped > 0.0 ? 1 : -1;

  v120 = (int32_t) llround (clamped * 120.0);
  if (v120 > -30 && v120 < 30)
    v120 = clamped > 0.0 ? 30 : -30;

  /* Wayland standard wheel step: 15.0 logical pixels per full notch (120 units) */
  *out_discrete = disc;
  *out_value120 = v120;
  *out_pixels = ((double) v120 / 120.0) * 15.0;
}

gboolean
meta_ai_wayland_seat_has_pressed_buttons (MetaAiWaylandSeat *ai_seat)
{
  return ai_seat != NULL &&
         ai_seat->pressed_buttons != NULL &&
         ai_seat->pressed_buttons->len > 0;
}

gboolean
meta_ai_wayland_seat_pointer_button_at (MetaAiWaylandSeat  *ai_seat,
                                        MetaWaylandSurface *surface,
                                        double              rel_x,
                                        double              rel_y,
                                        uint32_t            button,
                                        gboolean            pressed)
{
  struct wl_client *client;
  struct wl_list *list;
  struct wl_resource *res;
  uint32_t linux_btn;
  uint32_t serial;
  uint32_t t;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  ai_seat->last_x = rel_x;
  ai_seat->last_y = rel_y;
  ensure_pointer_focus (ai_seat, surface, rel_x, rel_y);
  client = wl_resource_get_client (surface->resource);
  list = resolve_pointer_resources (ai_seat, client);
  if (!list)
    return FALSE;

  linux_btn = button_to_linux_code (button);
  serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
  t = now_ms ();

  if (pressed)
    {
      g_array_append_val (ai_seat->pressed_buttons, linux_btn);
      /* Record popup grab serial on the seat pointer so xdg_popup context menus succeed */
      if (ai_seat->base.pointer)
        meta_wayland_pointer_set_ai_grab_serial (ai_seat->base.pointer, serial);
      if (ai_seat->compositor && ai_seat->compositor->seat &&
          ai_seat->compositor->seat->pointer)
        meta_wayland_pointer_set_ai_grab_serial (ai_seat->compositor->seat->pointer, serial);
    }
  else
    {
      for (guint i = 0; i < ai_seat->pressed_buttons->len; i++)
        {
          if (g_array_index (ai_seat->pressed_buttons, uint32_t, i) == linux_btn)
            {
              g_array_remove_index (ai_seat->pressed_buttons, i);
              break;
            }
        }
    }

  /* Emit motion in its own wl_pointer.frame FIRST, then button in a second frame
   * within the same wl_display_flush_clients() burst.
   * XWayland buffers wl_pointer.motion until wl_pointer.frame while pointer_handle_button()
   * queues X11 ButtonPress/Release immediately; if motion and button share one frame,
   * ButtonPress lands at the *previous* cursor coordinate instead of (rel_x, rel_y).
   */
  wl_resource_for_each (res, list)
    {
      wl_pointer_send_motion (res, t,
                              wl_fixed_from_double (rel_x),
                              wl_fixed_from_double (rel_y));
    }
  send_pointer_frame_list (list);

  wl_resource_for_each (res, list)
    {
      wl_pointer_send_button (res, serial, t, linux_btn,
                              pressed ? WL_POINTER_BUTTON_STATE_PRESSED
                                      : WL_POINTER_BUTTON_STATE_RELEASED);
    }
  send_pointer_frame_list (list);
  wl_display_flush_clients (ai_seat->compositor->wayland_display);
  return TRUE;
}

gboolean
meta_ai_wayland_seat_pointer_button (MetaAiWaylandSeat  *ai_seat,
                                     MetaWaylandSurface *surface,
                                     uint32_t            button,
                                     gboolean            pressed)
{
  if (!ai_seat)
    return FALSE;

  return meta_ai_wayland_seat_pointer_button_at (ai_seat, surface,
                                                 ai_seat->last_x,
                                                 ai_seat->last_y,
                                                 button, pressed);
}

gboolean
meta_ai_wayland_seat_pointer_scroll_at (MetaAiWaylandSeat  *ai_seat,
                                        MetaWaylandSurface *surface,
                                        double              rel_x,
                                        double              rel_y,
                                        double              dx,
                                        double              dy)
{
  struct wl_client *client;
  struct wl_list *list;
  struct wl_resource *res;
  int32_t dx_disc = 0, dx_v120 = 0;
  int32_t dy_disc = 0, dy_v120 = 0;
  double dx_px = 0.0, dy_px = 0.0;
  uint32_t t;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  ai_seat->last_x = rel_x;
  ai_seat->last_y = rel_y;
  ensure_pointer_focus (ai_seat, surface, rel_x, rel_y);
  client = wl_resource_get_client (surface->resource);
  list = resolve_pointer_resources (ai_seat, client);
  if (!list)
    return FALSE;

  compute_wheel_axis (dx, &dx_disc, &dx_v120, &dx_px);
  compute_wheel_axis (dy, &dy_disc, &dy_v120, &dy_px);

  t = now_ms ();

  /* Frame 1: commit pointer position first so XWayland moves the cursor before scrolling */
  wl_resource_for_each (res, list)
    {
      wl_pointer_send_motion (res, t,
                              wl_fixed_from_double (rel_x),
                              wl_fixed_from_double (rel_y));
    }
  send_pointer_frame_list (list);

  if (dx_disc == 0 && dy_disc == 0)
    {
      wl_display_flush_clients (ai_seat->compositor->wayland_display);
      return TRUE;
    }

  /* Frame 2: emit wheel axis events at the committed coordinate */
  wl_resource_for_each (res, list)
    {
      int ver = wl_resource_get_version (res);

      if (ver >= WL_POINTER_AXIS_SOURCE_SINCE_VERSION)
        wl_pointer_send_axis_source (res, WL_POINTER_AXIS_SOURCE_WHEEL);

      if (dy_disc != 0)
        {
          if (ver >= WL_POINTER_AXIS_VALUE120_SINCE_VERSION)
            wl_pointer_send_axis_value120 (res, WL_POINTER_AXIS_VERTICAL_SCROLL, dy_v120);
          else if (ver >= WL_POINTER_AXIS_DISCRETE_SINCE_VERSION)
            wl_pointer_send_axis_discrete (res, WL_POINTER_AXIS_VERTICAL_SCROLL, dy_disc);
          wl_pointer_send_axis (res, t, WL_POINTER_AXIS_VERTICAL_SCROLL,
                                wl_fixed_from_double (dy_px));
        }

      if (dx_disc != 0)
        {
          if (ver >= WL_POINTER_AXIS_VALUE120_SINCE_VERSION)
            wl_pointer_send_axis_value120 (res, WL_POINTER_AXIS_HORIZONTAL_SCROLL, dx_v120);
          else if (ver >= WL_POINTER_AXIS_DISCRETE_SINCE_VERSION)
            wl_pointer_send_axis_discrete (res, WL_POINTER_AXIS_HORIZONTAL_SCROLL, dx_disc);
          wl_pointer_send_axis (res, t, WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                                wl_fixed_from_double (dx_px));
        }
    }
  send_pointer_frame_list (list);
  wl_display_flush_clients (ai_seat->compositor->wayland_display);
  return TRUE;
}

gboolean
meta_ai_wayland_seat_pointer_scroll (MetaAiWaylandSeat  *ai_seat,
                                     MetaWaylandSurface *surface,
                                     double              dx,
                                     double              dy)
{
  if (!ai_seat)
    return FALSE;

  return meta_ai_wayland_seat_pointer_scroll_at (ai_seat, surface,
                                                 ai_seat->last_x,
                                                 ai_seat->last_y,
                                                 dx, dy);
}

static gboolean
send_evdev_keycode (MetaAiWaylandSeat  *ai_seat,
                    MetaWaylandSurface *surface,
                    uint32_t            keycode,
                    gboolean            pressed)
{
  struct wl_client *client;
  MetaWaylandKeyboard *target_kb;
  uint32_t serial;
  uint32_t t;
  uint32_t mods_depressed = 0, mods_latched = 0, mods_locked = 0, group = 0;
  gboolean mods_changed;
  gboolean sent;

  client = wl_resource_get_client (surface->resource);
  target_kb = resolve_keyboard_for_client (ai_seat, client);
  if (!target_kb)
    return FALSE;

  ensure_keyboard_focus (ai_seat, surface);
  serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
  t = now_ms ();

  if (pressed)
    {
      g_array_append_val (ai_seat->pressed_keys, keycode);
    }
  else
    {
      for (guint i = 0; i < ai_seat->pressed_keys->len; i++)
        {
          if (g_array_index (ai_seat->pressed_keys, uint32_t, i) == keycode)
            {
              g_array_remove_index (ai_seat->pressed_keys, i);
              break;
            }
        }
    }

  sent = meta_wayland_keyboard_ai_send_key (target_kb, surface, serial, t, keycode, pressed);

  mods_changed = meta_wayland_keyboard_ai_update_xkb_key (ai_seat->base.keyboard,
                                                          keycode, pressed,
                                                          &mods_depressed,
                                                          &mods_latched,
                                                          &mods_locked,
                                                          &group);
  if (mods_changed)
    {
      uint32_t mod_serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
      meta_wayland_keyboard_ai_send_modifiers (target_kb, surface, mod_serial,
                                               mods_depressed, mods_latched, mods_locked, group);
    }

  wl_display_flush_clients (ai_seat->compositor->wayland_display);
  return sent;
}

gboolean
meta_ai_wayland_seat_key_event (MetaAiWaylandSeat  *ai_seat,
                                MetaWaylandSurface *surface,
                                uint32_t            keyval,
                                gboolean            pressed)
{
  uint32_t keycode = 0;
  gboolean needs_shift = FALSE;

  if (!ai_seat || !surface || !surface->resource || !ai_seat->base.keyboard)
    return FALSE;

  if (!meta_wayland_keyboard_find_keycode_for_keyval (ai_seat->base.keyboard,
                                                      keyval, &keycode, &needs_shift))
    return FALSE;

  return send_evdev_keycode (ai_seat, surface, keycode, pressed);
}

gboolean
meta_ai_wayland_seat_type_utf8_fallback (MetaAiWaylandSeat  *ai_seat,
                                         MetaWaylandSurface *surface,
                                         const char         *utf8_text)
{
  uint32_t shift_kc = 0;
  gboolean have_shift = FALSE;
  gboolean any_sent = FALSE;

  if (!ai_seat || !surface || !surface->resource || !ai_seat->base.keyboard || !utf8_text)
    return FALSE;

  if (utf8_text[0] == '\0')
    return TRUE;

  /* Pre-validate that EVERY character can be typed via XKB keycodes before
   * sending any keys; otherwise reject cleanly so callers can fall back to
   * clipboard-based paste without dropping non-ASCII characters (e.g. Japanese).
   */
  for (const char *p = utf8_text; *p; p = g_utf8_next_char (p))
    {
      gunichar ch = g_utf8_get_char (p);
      uint32_t keyval;
      uint32_t keycode = 0;
      gboolean needs_shift = FALSE;

      if (ch == '\n' || ch == '\r')
        keyval = XKB_KEY_Return;
      else if (ch == '\t')
        keyval = XKB_KEY_Tab;
      else
        keyval = (uint32_t) xkb_utf32_to_keysym ((uint32_t) ch);

      if (keyval == XKB_KEY_NoSymbol)
        return FALSE;

      if (!meta_wayland_keyboard_find_keycode_for_keyval (ai_seat->base.keyboard,
                                                          keyval, &keycode, &needs_shift))
        return FALSE;
    }

  have_shift = meta_wayland_keyboard_find_keycode_for_keyval (ai_seat->base.keyboard,
                                                              XKB_KEY_Shift_L,
                                                              &shift_kc, NULL);

  for (const char *p = utf8_text; *p; p = g_utf8_next_char (p))
    {
      gunichar ch = g_utf8_get_char (p);
      uint32_t keyval;
      uint32_t keycode = 0;
      gboolean needs_shift = FALSE;

      if (ch == '\n' || ch == '\r')
        keyval = XKB_KEY_Return;
      else if (ch == '\t')
        keyval = XKB_KEY_Tab;
      else
        keyval = (uint32_t) xkb_utf32_to_keysym ((uint32_t) ch);

      if (!meta_wayland_keyboard_find_keycode_for_keyval (ai_seat->base.keyboard,
                                                          keyval, &keycode, &needs_shift))
        return FALSE;

      if (needs_shift && have_shift)
        send_evdev_keycode (ai_seat, surface, shift_kc, TRUE);

      if (send_evdev_keycode (ai_seat, surface, keycode, TRUE))
        {
          send_evdev_keycode (ai_seat, surface, keycode, FALSE);
          any_sent = TRUE;
        }

      if (needs_shift && have_shift)
        send_evdev_keycode (ai_seat, surface, shift_kc, FALSE);
    }

  return any_sent;
}

MetaWaylandTextInput *
meta_ai_wayland_seat_get_text_input (MetaAiWaylandSeat *ai_seat)
{
  return ai_seat ? ai_seat->base.text_input : NULL;
}

gboolean
meta_ai_wayland_seat_sync_clipboard_offer (MetaAiWaylandSeat  *ai_seat,
                                           MetaWaylandSurface *surface)
{
  struct wl_client *client;

  if (!ai_seat || !surface || !surface->resource || !ai_seat->compositor)
    return FALSE;

  client = wl_resource_get_client (surface->resource);
  if (!client)
    return FALSE;

  meta_wayland_data_device_ai_send_selection (&ai_seat->base.data_device, client);
  if (ai_seat->compositor->seat)
    meta_wayland_data_device_ai_send_selection (&ai_seat->compositor->seat->data_device, client);

  if (ai_seat->compositor->wayland_display)
    wl_display_flush_clients (ai_seat->compositor->wayland_display);

  return TRUE;
}

gboolean
meta_ai_wayland_seat_send_clipboard_bytes (MetaAiWaylandSeat  *ai_seat,
                                           MetaWaylandSurface *surface,
                                           GBytes             *utf8_bytes)
{
  struct wl_client *client;

  if (!ai_seat || !surface || !surface->resource || !ai_seat->compositor)
    return FALSE;

  client = wl_resource_get_client (surface->resource);
  if (!client)
    return FALSE;

  /* Deliver seat1-isolated bytes offer exclusively to this target client without
   * altering seat0's MetaSelection / St.Clipboard or focus_client (SEC-19).
   */
  meta_wayland_data_device_ai_send_bytes_offer (&ai_seat->base.data_device,
                                                client, utf8_bytes);
  if (ai_seat->compositor->seat)
    meta_wayland_data_device_ai_send_bytes_offer (&ai_seat->compositor->seat->data_device,
                                                  client, utf8_bytes);

  if (ai_seat->compositor->wayland_display)
    wl_display_flush_clients (ai_seat->compositor->wayland_display);

  return TRUE;
}

void
meta_ai_wayland_seat_restore_seat0_clipboard_offer (MetaAiWaylandSeat  *ai_seat,
                                                    MetaWaylandSurface *surface)
{
  struct wl_client *client;

  if (!ai_seat || !surface || !surface->resource || !ai_seat->compositor)
    return;

  client = wl_resource_get_client (surface->resource);
  if (!client)
    return;

  meta_wayland_data_device_ai_send_bytes_offer (&ai_seat->base.data_device,
                                                client, NULL);
  if (ai_seat->compositor->seat &&
      ai_seat->compositor->seat->data_device.focus_client == client)
    {
      meta_wayland_data_device_ai_send_selection (
        &ai_seat->compositor->seat->data_device, client);
    }

  if (ai_seat->compositor->wayland_display)
    wl_display_flush_clients (ai_seat->compositor->wayland_display);
}

void
meta_ai_wayland_seat_unfocus_surface (MetaAiWaylandSeat  *ai_seat,
                                      MetaWaylandSurface *surface)
{
  if (!ai_seat || !surface)
    return;

  if (ai_seat->pointer_focus == surface)
    {
      if (surface->resource)
        {
          struct wl_client *client = wl_resource_get_client (surface->resource);
          struct wl_list *list = resolve_pointer_resources (ai_seat, client);
          if (list)
            {
              for (guint i = 0; i < ai_seat->pressed_buttons->len; i++)
                {
                  uint32_t btn = g_array_index (ai_seat->pressed_buttons, uint32_t, i);
                  uint32_t serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
                  struct wl_resource *res;
                  wl_resource_for_each (res, list)
                    wl_pointer_send_button (res, serial, now_ms (), btn,
                                            WL_POINTER_BUTTON_STATE_RELEASED);
                }
              send_pointer_frame_list (list);
            }
        }
      g_array_set_size (ai_seat->pressed_buttons, 0);
      ensure_pointer_focus (ai_seat, NULL, 0, 0);
    }

  if (ai_seat->keyboard_focus == surface)
    {
      if (surface->resource)
        {
          struct wl_client *client = wl_resource_get_client (surface->resource);
          MetaWaylandKeyboard *kb = resolve_keyboard_for_client (ai_seat, client);
          if (kb)
            {
              for (guint i = 0; i < ai_seat->pressed_keys->len; i++)
                {
                  uint32_t kc = g_array_index (ai_seat->pressed_keys, uint32_t, i);
                  uint32_t serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
                  meta_wayland_keyboard_ai_send_key (kb, surface, serial, now_ms (), kc, FALSE);
                }
              meta_wayland_keyboard_ai_send_modifiers (
                kb, surface,
                wl_display_next_serial (ai_seat->compositor->wayland_display),
                0, 0, 0, 0);
            }
        }
      g_array_set_size (ai_seat->pressed_keys, 0);
      if (ai_seat->base.keyboard)
        meta_wayland_keyboard_ai_reset_xkb_state (ai_seat->base.keyboard);
      ensure_keyboard_focus (ai_seat, NULL);
    }

  if (ai_seat->compositor && ai_seat->compositor->wayland_display)
    wl_display_flush_clients (ai_seat->compositor->wayland_display);
}

void
meta_ai_wayland_seat_release_all (MetaAiWaylandSeat *ai_seat)
{
  if (!ai_seat)
    return;

  if (ai_seat->pointer_focus && ai_seat->pointer_focus->resource)
    {
      struct wl_client *client = wl_resource_get_client (ai_seat->pointer_focus->resource);
      struct wl_list *list = resolve_pointer_resources (ai_seat, client);
      if (list)
        {
          for (guint i = 0; i < ai_seat->pressed_buttons->len; i++)
            {
              uint32_t btn = g_array_index (ai_seat->pressed_buttons, uint32_t, i);
              uint32_t serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
              struct wl_resource *res;
              wl_resource_for_each (res, list)
                wl_pointer_send_button (res, serial, now_ms (), btn, WL_POINTER_BUTTON_STATE_RELEASED);
            }
          send_pointer_frame_list (list);
        }
    }
  g_array_set_size (ai_seat->pressed_buttons, 0);

  if (ai_seat->keyboard_focus && ai_seat->keyboard_focus->resource)
    {
      struct wl_client *client = wl_resource_get_client (ai_seat->keyboard_focus->resource);
      MetaWaylandKeyboard *kb = resolve_keyboard_for_client (ai_seat, client);
      if (kb)
        {
          for (guint i = 0; i < ai_seat->pressed_keys->len; i++)
            {
              uint32_t kc = g_array_index (ai_seat->pressed_keys, uint32_t, i);
              uint32_t serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
              meta_wayland_keyboard_ai_send_key (kb, ai_seat->keyboard_focus, serial,
                                                 now_ms (), kc, FALSE);
            }
          meta_wayland_keyboard_ai_send_modifiers (kb, ai_seat->keyboard_focus,
                                                   wl_display_next_serial (ai_seat->compositor->wayland_display),
                                                   0, 0, 0, 0);
        }
    }
  g_array_set_size (ai_seat->pressed_keys, 0);
  if (ai_seat->base.keyboard)
    meta_wayland_keyboard_ai_reset_xkb_state (ai_seat->base.keyboard);

  ensure_pointer_focus (ai_seat, NULL, 0, 0);
  ensure_keyboard_focus (ai_seat, NULL);
  if (ai_seat->compositor && ai_seat->compositor->wayland_display)
    wl_display_flush_clients (ai_seat->compositor->wayland_display);
}
