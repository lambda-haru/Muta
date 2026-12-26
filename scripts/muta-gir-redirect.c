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

/*
 * Remove this shim from LD_PRELOAD once ld.so has loaded it into gnome-shell.
 * gnome-shell keeps the intercepted symbols for its entire lifetime, while child
 * processes (Snap/Flatpak apps, terminals, portals, bwrap) inherit a clean LD_PRELOAD.
 */
__attribute__((constructor))
static void
muta_strip_self_from_ld_preload (void)
{
  const char *preload = getenv ("LD_PRELOAD");
  const char *needle = "libmuta-gir-redirect.so";
  size_t nlen;
  char out[4096];
  size_t out_len = 0;
  const char *p;

  if (!preload || !strstr (preload, needle))
    return;

  nlen = strlen (needle);
  out[0] = '\0';
  p = preload;

  while (*p)
    {
      const char *start;
      size_t len;

      while (*p == ':' || *p == ' ' || *p == '\t')
        p++;
      if (!*p)
        break;
      start = p;
      while (*p && *p != ':' && *p != ' ' && *p != '\t')
        p++;
      len = (size_t) (p - start);

      if (len >= nlen && memcmp (start + len - nlen, needle, nlen) == 0)
        continue;

      if (out_len > 0 && out_len + 1 < sizeof (out))
        out[out_len++] = ':';
      if (out_len + len < sizeof (out))
        {
          memcpy (out + out_len, start, len);
          out_len += len;
          out[out_len] = '\0';
        }
    }

  if (out_len == 0)
    unsetenv ("LD_PRELOAD");
  else
    setenv ("LD_PRELOAD", out, 1);
}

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
