/*
 * Muta AI Seat Manager — Public GIR-introspected API
 *
 * Exposes window ownership, access control, hybrid seat1 input injection,
 * isolated clipboard, and zero-copy memfd capture to GNOME Shell (GJS).
 */

#pragma once

#include <glib-object.h>
#include <stdint.h>

#include "meta/common.h"
#include "meta/types.h"
#include "mtk/mtk.h"

G_BEGIN_DECLS

/**
 * MetaAiOwner:
 * @META_AI_OWNER_USER: Window is owned exclusively by the human user (seat0).
 * @META_AI_OWNER_AI: Window is owned by the AI agent (seat1); seat0 client input blocked.
 * @META_AI_OWNER_SHARED: Shared collaborative window with human-priority preemption.
 */
typedef enum
{
  META_AI_OWNER_USER   = 0,
  META_AI_OWNER_AI     = 1,
  META_AI_OWNER_SHARED = 2,
} MetaAiOwner;

/**
 * MetaAiSharedMode:
 * @META_AI_SHARED_MODE_MEDIATED: Human input immediately pauses seat1 until resumed.
 * @META_AI_SHARED_MODE_PASSTHROUGH: Concurrent seat0 + seat1 delivery for multi-seat apps.
 */
typedef enum
{
  META_AI_SHARED_MODE_MEDIATED    = 0,
  META_AI_SHARED_MODE_PASSTHROUGH = 1,
} MetaAiSharedMode;

#define META_AI_SEAT_ERROR (meta_ai_seat_error_quark ())
META_EXPORT
GQuark meta_ai_seat_error_quark (void);

typedef enum
{
  META_AI_SEAT_ERROR_PERMISSION_DENIED,
  META_AI_SEAT_ERROR_PAUSED_BY_USER,
  META_AI_SEAT_ERROR_SEAT_GRABBED,
  META_AI_SEAT_ERROR_NOT_FOUND,
  META_AI_SEAT_ERROR_UNSUPPORTED,
} MetaAiSeatError;

#define META_TYPE_AI_SEAT_MANAGER (meta_ai_seat_manager_get_type ())
META_EXPORT
G_DECLARE_FINAL_TYPE (MetaAiSeatManager,
                      meta_ai_seat_manager,
                      META, AI_SEAT_MANAGER,
                      GObject)

META_EXPORT
gboolean meta_ai_seat_manager_set_window_owner (MetaAiSeatManager  *manager,
                                                uint64_t            window_id,
                                                MetaAiOwner         owner,
                                                GError            **error);

META_EXPORT
void meta_ai_seat_manager_set_window_readable (MetaAiSeatManager *manager,
                                               uint64_t           window_id,
                                               gboolean           readable);

META_EXPORT
void meta_ai_seat_manager_set_read_scope (MetaAiSeatManager *manager,
                                          gboolean           all_windows);

META_EXPORT
gboolean meta_ai_seat_manager_get_read_scope (MetaAiSeatManager *manager);

META_EXPORT
void meta_ai_seat_manager_set_shared_mode (MetaAiSeatManager *manager,
                                           uint64_t           window_id,
                                           MetaAiSharedMode   mode);

META_EXPORT
gboolean meta_ai_seat_manager_resume_shared_window (MetaAiSeatManager *manager,
                                                    uint64_t           window_id);

META_EXPORT
gboolean meta_ai_seat_manager_pause_shared_window (MetaAiSeatManager *manager,
                                                   uint64_t           window_id);

META_EXPORT
void meta_ai_seat_manager_set_inherit_mode (MetaAiSeatManager *manager,
                                            int                mode);

META_EXPORT
void meta_ai_seat_manager_set_boost_active (MetaAiSeatManager *manager,
                                            gboolean           active);

META_EXPORT
void meta_ai_seat_manager_set_denied_app_patterns (MetaAiSeatManager  *manager,
                                                   const char * const *patterns);

META_EXPORT
gboolean meta_ai_seat_manager_inject_pointer_move (MetaAiSeatManager  *manager,
                                                   uint64_t            window_id,
                                                   double              rel_x,
                                                   double              rel_y,
                                                   GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_inject_pointer_button (MetaAiSeatManager  *manager,
                                                     uint64_t            window_id,
                                                     uint32_t            button,
                                                     gboolean            pressed,
                                                     GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_inject_pointer_button_at (MetaAiSeatManager  *manager,
                                                        uint64_t            window_id,
                                                        double              rel_x,
                                                        double              rel_y,
                                                        uint32_t            button,
                                                        gboolean            pressed,
                                                        GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_inject_pointer_scroll (MetaAiSeatManager  *manager,
                                                     uint64_t            window_id,
                                                     double              dx,
                                                     double              dy,
                                                     GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_inject_pointer_scroll_at (MetaAiSeatManager  *manager,
                                                        uint64_t            window_id,
                                                        double              rel_x,
                                                        double              rel_y,
                                                        double              dx,
                                                        double              dy,
                                                        GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_inject_key_event (MetaAiSeatManager  *manager,
                                                uint64_t            window_id,
                                                uint32_t            keyval,
                                                gboolean            pressed,
                                                GError            **error);

META_EXPORT
gboolean meta_ai_seat_manager_commit_text (MetaAiSeatManager  *manager,
                                           uint64_t            window_id,
                                           const char         *utf8_text,
                                           GError            **error);

META_EXPORT
void meta_ai_seat_manager_set_clipboard (MetaAiSeatManager *manager,
                                         const char        *mime,
                                         GBytes            *data);

META_EXPORT
GBytes * meta_ai_seat_manager_get_clipboard (MetaAiSeatManager *manager,
                                             const char        *mime);

META_EXPORT
gboolean meta_ai_seat_manager_sync_clipboard_to_window (MetaAiSeatManager *manager,
                                                        uint64_t           window_id);

META_EXPORT
uint64_t meta_ai_seat_manager_get_clipboard_serial (MetaAiSeatManager *manager);

META_EXPORT
gboolean meta_ai_seat_manager_begin_clipboard_capture (MetaAiSeatManager *manager,
                                                       uint64_t           window_id);

META_EXPORT
void meta_ai_seat_manager_end_clipboard_capture (MetaAiSeatManager *manager);

META_EXPORT
void meta_ai_seat_manager_restore_client_clipboard (MetaAiSeatManager *manager,
                                                    uint64_t           window_id);

META_EXPORT
int meta_ai_seat_manager_capture_window_memfd (MetaAiSeatManager  *manager,
                                               uint64_t            window_id,
                                               MtkRectangle       *crop,
                                               uint32_t           *width,
                                               uint32_t           *height,
                                               uint32_t           *stride,
                                               GError            **error);

META_EXPORT
uint64_t meta_ai_seat_manager_lookup_window_by_wayland_handle (MetaAiSeatManager *manager,
                                                               const char        *handle);

META_EXPORT
void meta_ai_seat_manager_emergency_reset_seat (MetaAiSeatManager *manager);

G_END_DECLS
