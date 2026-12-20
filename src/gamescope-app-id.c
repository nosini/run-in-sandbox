/* Gamescope's Wayland backend sets the same libdecor app ID on every
 * desktop window. Substitute the sandbox's desktop file ID at that call,
 * leaving other IDs (including any future gamescope override) alone. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>

struct libdecor_frame;
static const char *app_id;

__attribute__((constructor))
static void gamescope_init(void)
{
    /* The launcher sets these only for gamescope. Drop them before it
     * starts Xwayland, the inner sandbox or any other child. */
    const char *id = getenv("SANDBOX_GAMESCOPE_APP_ID");
    if (id && *id)
        app_id = strdup(id);
    unsetenv("SANDBOX_GAMESCOPE_APP_ID");
    unsetenv("LD_PRELOAD");
}

void libdecor_frame_set_app_id(struct libdecor_frame *frame, const char *id)
{
    void (*set_id)(struct libdecor_frame *, const char *) =
        dlsym(RTLD_NEXT, "libdecor_frame_set_app_id");
    if (set_id)
        set_id(frame, app_id && id && !strcmp(id, "gamescope") ? app_id : id);
}
