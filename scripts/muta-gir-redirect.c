/*
 * muta-gir-redirect.c
 *
 * Lightweight LD_PRELOAD shim allowing system gnome-shell to load Muta's
 * custom libmutter and typelibs from $MUTA_PREFIX (default: /opt/muta)
 * instead of the hardcoded /usr/lib/<multiarch>/mutter-<api> path.
 *
 * Without this, gnome-shell's hardcoded gi_repository_prepend_library_path()
 * causes libgirepository to dlopen() the system libmutter-clutter/cogl/mtk
 * alongside /opt/muta's copy, triggering duplicate GType registration aborts.
 */

#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef void (*gi_prepend_fn) (void *repository, const char *directory);

static const char *
maybe_redirect_mutter_dir (const char *directory, char *buf, size_t buf_size)
{
  const char *prefix;
  const char *needle = "/mutter-";
  const char *pos;
  const char *rel;

  if (!directory)
    return directory;

  /* Match both /usr/lib/... (Debian/Ubuntu/Arch) and /usr/lib64/... (Fedora/RHEL/openSUSE) */
  if (strncmp (directory, "/usr/lib/", 9) != 0 &&
      strncmp (directory, "/usr/lib64/", 11) != 0)
    return directory;

  pos = strstr (directory, needle);
  if (!pos)
    return directory;

  prefix = getenv ("MUTA_PREFIX");
  if (!prefix || prefix[0] == '\0')
    prefix = "/opt/muta";

  /* Keep the exact libdir/multiarch/mutter-<api> suffix */
  rel = directory + strlen ("/usr/");
  if (snprintf (buf, buf_size, "%s/%s", prefix, rel) >= (int) buf_size)
    return directory;

  if (access (buf, R_OK | X_OK) == 0)
    return buf;

  return directory;
}

void
gi_repository_prepend_search_path (void *repository, const char *directory)
{
  static gi_prepend_fn real_fn = NULL;
  char redirected[1024];

  if (!real_fn)
    real_fn = (gi_prepend_fn) dlsym (RTLD_NEXT, "gi_repository_prepend_search_path");

  if (real_fn)
    real_fn (repository, maybe_redirect_mutter_dir (directory, redirected, sizeof (redirected)));
}

void
gi_repository_prepend_library_path (void *repository, const char *directory)
{
  static gi_prepend_fn real_fn = NULL;
  char redirected[1024];

  if (!real_fn)
    real_fn = (gi_prepend_fn) dlsym (RTLD_NEXT, "gi_repository_prepend_library_path");

  if (real_fn)
    real_fn (repository, maybe_redirect_mutter_dir (directory, redirected, sizeof (redirected)));
}
