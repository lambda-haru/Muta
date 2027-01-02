/*
 * Muta AI Seat Manager — Private compositor hooks
 */

#pragma once

#include <wayland-server.h>

#include "clutter/clutter.h"
#include "meta/display.h"
#include "meta/meta-ai-seat-manager.h"
#include "meta/window.h"
#include "wayland/meta-wayland-data-source.h"
#include "wayland/meta-wayland-types.h"

MetaAiSeatManager * meta_ai_seat_manager_new (MetaDisplay *display);

void meta_ai_seat_manager_shutdown (MetaAiSeatManager *manager);

/* Called from meta-wayland-seat.c before delivering seat0 events to a surface.
 * Returns TRUE if the event should be blocked from reaching the client.
 */
gboolean meta_ai_seat_manager_filter_user_event (MetaAiSeatManager  *manager,
                                                 MetaWaylandSurface *surface,
                                                 const ClutterEvent *event);

/* Called from meta_window_set_transient_for() to inherit OWNER_AI on child windows. */
void meta_ai_seat_manager_inherit_transient_owner (MetaAiSeatManager *manager,
                                                   MetaWindow        *child,
                                                   MetaWindow        *parent);

/* Called from meta-wayland-activation.c when an xdg_activation_v1 token activates a window. */
void meta_ai_seat_manager_on_xdg_activation (MetaAiSeatManager *manager,
                                             MetaWindow        *target,
                                             MetaWindow        *source);

/* Called when a new window is managed so XWayland windows join the xwayland_owner group. */
void meta_ai_seat_manager_on_window_created (MetaAiSeatManager *manager,
                                             MetaWindow        *window);

/* Called from meta_window_unmanage() so weak/focus/surface refs never dangle. */
void meta_ai_seat_manager_on_window_unmanaged (MetaAiSeatManager *manager,
                                               MetaWindow        *window);

/* Called from meta-wayland-data-device.c to capture AI Ctrl+C selection into seat1
 * without modifying or leaking seat0's MetaSelection / St.Clipboard (SEC-19).
 */
gboolean meta_ai_seat_manager_try_intercept_selection (MetaAiSeatManager     *manager,
                                                       struct wl_client      *client,
                                                       MetaWaylandDataSource *source);

/* Internal MetaWindow state helpers (defined in core/window.c) */
void meta_window_set_ai_state_internal (MetaWindow       *window,
                                        MetaAiOwner       owner,
                                        gboolean          readable,
                                        gboolean          paused_by_user,
                                        MetaAiSharedMode  shared_mode);

void meta_window_set_ai_focus_internal (MetaWindow *window,
                                        gboolean    has_ai_focus);
