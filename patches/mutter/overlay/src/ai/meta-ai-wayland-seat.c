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
#include <string.h>
#include <wayland-server.h>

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
  meta_wayland_pointer_create_new_resource (seat->pointer, client, resource, id);
}

static void
ai_seat_get_keyboard (struct wl_client   *client,
                      struct wl_resource *resource,
                      uint32_t            id)
{
  MetaWaylandSeat *seat = wl_resource_get_user_data (resource);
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
      struct wl_list *old_list = resolve_pointer_resources (ai_seat, old_client);
      if (old_list)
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

static void
ensure_keyboard_focus (MetaAiWaylandSeat  *ai_seat,
                       MetaWaylandSurface *surface)
{
  struct wl_display *display = ai_seat->compositor->wayland_display;

  if (ai_seat->keyboard_focus == surface)
    return;

  if (ai_seat->keyboard_focus && ai_seat->keyboard_focus->resource)
    {
      uint32_t serial = wl_display_next_serial (display);
      if (ai_seat->base.keyboard)
        meta_wayland_keyboard_ai_send_leave (ai_seat->base.keyboard,
                                             ai_seat->keyboard_focus, serial);
      if (ai_seat->compositor->seat && ai_seat->compositor->seat->keyboard)
        meta_wayland_keyboard_ai_send_leave (ai_seat->compositor->seat->keyboard,
                                             ai_seat->keyboard_focus, serial);

      wl_list_remove (&ai_seat->keyboard_focus_destroy.link);
      wl_list_init (&ai_seat->keyboard_focus_destroy.link);
      ai_seat->keyboard_focus = NULL;
    }

  if (surface && surface->resource)
    {
      uint32_t serial = wl_display_next_serial (display);

      ai_seat->keyboard_focus = surface;
      wl_resource_add_destroy_listener (surface->resource, &ai_seat->keyboard_focus_destroy);

      if (ai_seat->base.keyboard)
        meta_wayland_keyboard_ai_send_enter (ai_seat->base.keyboard, surface, serial);
      if (ai_seat->compositor->seat && ai_seat->compositor->seat->keyboard)
        meta_wayland_keyboard_ai_send_enter (ai_seat->compositor->seat->keyboard, surface, serial);
    }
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

  if (compositor && compositor->tablet_manager)
    seat->tablet_seat = meta_wayland_tablet_manager_ensure_seat (compositor->tablet_manager, seat);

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
  if (!ai_seat)
    return;

  meta_ai_wayland_seat_release_all (ai_seat);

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
  return TRUE;
}

gboolean
meta_ai_wayland_seat_pointer_button (MetaAiWaylandSeat  *ai_seat,
                                     MetaWaylandSurface *surface,
                                     uint32_t            button,
                                     gboolean            pressed)
{
  struct wl_client *client;
  struct wl_list *list;
  struct wl_resource *res;
  uint32_t linux_btn;
  uint32_t serial;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  ensure_pointer_focus (ai_seat, surface, ai_seat->last_x, ai_seat->last_y);
  client = wl_resource_get_client (surface->resource);
  list = resolve_pointer_resources (ai_seat, client);
  if (!list)
    return FALSE;

  linux_btn = button_to_linux_code (button);
  serial = wl_display_next_serial (ai_seat->compositor->wayland_display);

  if (pressed)
    {
      g_array_append_val (ai_seat->pressed_buttons, linux_btn);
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

  wl_resource_for_each (res, list)
    {
      wl_pointer_send_button (res, serial, now_ms (), linux_btn,
                              pressed ? WL_POINTER_BUTTON_STATE_PRESSED
                                      : WL_POINTER_BUTTON_STATE_RELEASED);
    }
  send_pointer_frame_list (list);
  return TRUE;
}

gboolean
meta_ai_wayland_seat_pointer_scroll (MetaAiWaylandSeat  *ai_seat,
                                     MetaWaylandSurface *surface,
                                     double              dx,
                                     double              dy)
{
  struct wl_client *client;
  struct wl_list *list;
  struct wl_resource *res;
  uint32_t t;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  ensure_pointer_focus (ai_seat, surface, ai_seat->last_x, ai_seat->last_y);
  client = wl_resource_get_client (surface->resource);
  list = resolve_pointer_resources (ai_seat, client);
  if (!list)
    return FALSE;

  t = now_ms ();
  wl_resource_for_each (res, list)
    {
      if (dy != 0.0)
        wl_pointer_send_axis (res, t, WL_POINTER_AXIS_VERTICAL_SCROLL,
                              wl_fixed_from_double (dy));
      if (dx != 0.0)
        wl_pointer_send_axis (res, t, WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                              wl_fixed_from_double (dx));
    }
  send_pointer_frame_list (list);
  return TRUE;
}

gboolean
meta_ai_wayland_seat_key_event (MetaAiWaylandSeat  *ai_seat,
                                MetaWaylandSurface *surface,
                                uint32_t            keyval,
                                gboolean            pressed)
{
  uint32_t keycode = 0;
  uint32_t serial;
  uint32_t t;

  if (!ai_seat || !surface || !surface->resource)
    return FALSE;

  if (!ai_seat->base.keyboard)
    return FALSE;

  if (!meta_wayland_keyboard_find_keycode_for_keyval (ai_seat->base.keyboard,
                                                      keyval, &keycode))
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

  /* Prefer native seat1 wl_keyboard; fall back to seat0 per-client routing */
  if (meta_wayland_keyboard_ai_send_key (ai_seat->base.keyboard,
                                         surface, serial, t, keycode, pressed))
    return TRUE;

  if (ai_seat->compositor->seat && ai_seat->compositor->seat->keyboard)
    return meta_wayland_keyboard_ai_send_key (ai_seat->compositor->seat->keyboard,
                                              surface, serial, t, keycode, pressed);

  return FALSE;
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
      for (guint i = 0; i < ai_seat->pressed_keys->len; i++)
        {
          uint32_t kc = g_array_index (ai_seat->pressed_keys, uint32_t, i);
          uint32_t serial = wl_display_next_serial (ai_seat->compositor->wayland_display);
          if (!ai_seat->base.keyboard ||
              !meta_wayland_keyboard_ai_send_key (ai_seat->base.keyboard,
                                                  ai_seat->keyboard_focus, serial,
                                                  now_ms (), kc, FALSE))
            {
              if (ai_seat->compositor->seat && ai_seat->compositor->seat->keyboard)
                meta_wayland_keyboard_ai_send_key (ai_seat->compositor->seat->keyboard,
                                                   ai_seat->keyboard_focus, serial,
                                                   now_ms (), kc, FALSE);
            }
        }
    }
  g_array_set_size (ai_seat->pressed_keys, 0);

  ensure_pointer_focus (ai_seat, NULL, 0, 0);
  ensure_keyboard_focus (ai_seat, NULL);
}
