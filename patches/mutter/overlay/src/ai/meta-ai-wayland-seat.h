/*
 * Hybrid Wayland seat1 implementation:
 * - Exposes a real second `wl_seat` global ("seat1") for multi-seat-aware clients
 * - Falls back to per-client virtual routing on seat0 resources for single-seat clients
 * - Tracks held keys/buttons for clean emergency reset
 */

#pragma once

#include <glib.h>
#include <stdint.h>
#include <wayland-server.h>

#include "wayland/meta-wayland-text-input.h"
#include "wayland/meta-wayland-types.h"

typedef struct _MetaAiWaylandSeat MetaAiWaylandSeat;

MetaAiWaylandSeat * meta_ai_wayland_seat_new (MetaWaylandCompositor *compositor);

void meta_ai_wayland_seat_free (MetaAiWaylandSeat *ai_seat);

gboolean meta_ai_wayland_seat_pointer_move (MetaAiWaylandSeat  *ai_seat,
                                            MetaWaylandSurface *surface,
                                            double              rel_x,
                                            double              rel_y);

gboolean meta_ai_wayland_seat_pointer_button (MetaAiWaylandSeat  *ai_seat,
                                              MetaWaylandSurface *surface,
                                              uint32_t            button,
                                              gboolean            pressed);

gboolean meta_ai_wayland_seat_pointer_button_at (MetaAiWaylandSeat  *ai_seat,
                                                 MetaWaylandSurface *surface,
                                                 double              rel_x,
                                                 double              rel_y,
                                                 uint32_t            button,
                                                 gboolean            pressed);

gboolean meta_ai_wayland_seat_pointer_scroll (MetaAiWaylandSeat  *ai_seat,
                                              MetaWaylandSurface *surface,
                                              double              dx,
                                              double              dy);

gboolean meta_ai_wayland_seat_pointer_scroll_at (MetaAiWaylandSeat  *ai_seat,
                                                 MetaWaylandSurface *surface,
                                                 double              rel_x,
                                                 double              rel_y,
                                                 double              dx,
                                                 double              dy);

gboolean meta_ai_wayland_seat_has_pressed_buttons (MetaAiWaylandSeat *ai_seat);

gboolean meta_ai_wayland_seat_key_event (MetaAiWaylandSeat  *ai_seat,
                                         MetaWaylandSurface *surface,
                                         uint32_t            keyval,
                                         gboolean            pressed);

gboolean meta_ai_wayland_seat_type_utf8_fallback (MetaAiWaylandSeat  *ai_seat,
                                                  MetaWaylandSurface *surface,
                                                  const char         *utf8_text);

MetaWaylandTextInput * meta_ai_wayland_seat_get_text_input (MetaAiWaylandSeat *ai_seat);

gboolean meta_ai_wayland_seat_sync_clipboard_offer (MetaAiWaylandSeat  *ai_seat,
                                                    MetaWaylandSurface *surface);

gboolean meta_ai_wayland_seat_send_clipboard_bytes (MetaAiWaylandSeat  *ai_seat,
                                                    MetaWaylandSurface *surface,
                                                    GBytes             *utf8_bytes);

void meta_ai_wayland_seat_restore_seat0_clipboard_offer (MetaAiWaylandSeat  *ai_seat,
                                                         MetaWaylandSurface *surface);

void meta_ai_wayland_seat_unfocus_surface (MetaAiWaylandSeat  *ai_seat,
                                           MetaWaylandSurface *surface);

void meta_ai_wayland_seat_release_all (MetaAiWaylandSeat *ai_seat);
