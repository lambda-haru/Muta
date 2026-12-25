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

gboolean meta_ai_wayland_seat_pointer_scroll (MetaAiWaylandSeat  *ai_seat,
                                              MetaWaylandSurface *surface,
                                              double              dx,
                                              double              dy);

gboolean meta_ai_wayland_seat_key_event (MetaAiWaylandSeat  *ai_seat,
                                         MetaWaylandSurface *surface,
                                         uint32_t            keyval,
                                         gboolean            pressed);

void meta_ai_wayland_seat_release_all (MetaAiWaylandSeat *ai_seat);
