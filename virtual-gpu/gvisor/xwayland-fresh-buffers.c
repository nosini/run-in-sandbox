/* Preloaded into gamescope's private Xwayland when windows reach it in shared
 * memory. Xwayland draws a window's next frame into a buffer it has had back
 * from the compositor, and attaches the same wl_buffer again. Gamescope copies
 * a shared memory buffer to the GPU only the first time it sees the wl_buffer
 * and shows that copy from then on, so a window flickers between a few old
 * frames. Attach a new wl_buffer over the same memory each time instead.
 *
 * Xwayland keeps the wl_buffer it made and never notices: only the attached
 * object differs, and its release event is passed on. Needs no Wayland
 * headers; the declarations below are libwayland-client's stable ABI. */

#include <stdarg.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

struct wl_proxy;
struct wl_array;
struct wl_interface;
struct wl_message { const char *name, *signature; const struct wl_interface **types; };
struct wl_interface {
    const char *name;
    int version;
    int method_count;
    const struct wl_message *methods;
    int event_count;
    const struct wl_message *events;
};
union wl_argument {
    int32_t i; uint32_t u; int32_t f; const char *s; void *o; uint32_t n;
    struct wl_array *a; int32_t h;
};

#define WL_CLOSURE_MAX_ARGS 20
#define WL_MARSHAL_FLAG_DESTROY 1
#define SURFACE_ATTACH 1
#define POOL_CREATE_BUFFER 0
#define POOL_DESTROY 1
#define BUFFER_DESTROY 0

struct wl_proxy *wl_proxy_marshal_array_flags(struct wl_proxy *, uint32_t,
    const struct wl_interface *, uint32_t, uint32_t, union wl_argument *);
int wl_proxy_add_listener(struct wl_proxy *, void (**)(void), void *);
const void *wl_proxy_get_listener(struct wl_proxy *);
void *wl_proxy_get_user_data(struct wl_proxy *);
uint32_t wl_proxy_get_version(struct wl_proxy *);

/* A pool Xwayland has destroyed is kept for as long as its buffers are. */
struct pool { struct pool *next; struct wl_proxy *proxy; int buffers, destroyed; };
struct buffer {
    struct buffer *next;
    struct wl_proxy *proxy;
    struct pool *pool;
    const struct wl_interface *interface;
    union wl_argument args[6];
    struct copy *copies;
};
struct copy { struct copy *next; struct wl_proxy *proxy; struct buffer *buffer; };

static struct pool *pools;
static struct buffer *buffers;

__attribute__((constructor))
static void init(void)
{
    /* Not for the programs Xwayland starts, such as xkbcomp. */
    unsetenv("LD_PRELOAD");
}

/* A proxy starts with its interface; wl_proxy_get_interface() is only in
 * libwayland 1.24 and later. */
static const struct wl_interface *interface_of(struct wl_proxy *proxy)
{
    return *(const struct wl_interface *const *)proxy;
}

static void send_destroy(struct wl_proxy *proxy, uint32_t opcode)
{
    wl_proxy_marshal_array_flags(proxy, opcode, NULL, wl_proxy_get_version(proxy),
                                 WL_MARSHAL_FLAG_DESTROY, NULL);
}

static struct buffer *find_buffer(struct wl_proxy *proxy)
{
    struct buffer *b = buffers;
    while (b && b->proxy != proxy)
        b = b->next;
    return b;
}

static struct pool *find_pool(struct wl_proxy *proxy)
{
    struct pool *p = pools;
    while (p && p->proxy != proxy)
        p = p->next;
    return p;
}

static void drop_pool(struct pool *pool)
{
    struct pool **p = &pools;
    if (pool->buffers || !pool->destroyed)
        return;
    while (*p != pool)
        p = &(*p)->next;
    *p = pool->next;
    send_destroy(pool->proxy, POOL_DESTROY);
    free(pool);
}

static void copy_released(void *data, struct wl_proxy *proxy)
{
    struct copy *copy = data, **c = &copy->buffer->copies;
    struct buffer *buffer = copy->buffer;
    void (*const *listener)(void *, struct wl_proxy *);

    while (*c != copy)
        c = &(*c)->next;
    *c = copy->next;
    free(copy);
    send_destroy(proxy, BUFFER_DESTROY);

    /* The memory is free again once no copy of the buffer is in use. */
    listener = wl_proxy_get_listener(buffer->proxy);
    if (!buffer->copies && listener && listener[0])
        listener[0](wl_proxy_get_user_data(buffer->proxy), buffer->proxy);
}

static void (*copy_listener[])(void) = { (void (*)(void))copy_released };

static struct wl_proxy *new_copy(struct buffer *buffer)
{
    union wl_argument args[6];
    struct copy *copy = calloc(1, sizeof(*copy));

    if (!copy)
        return NULL;
    memcpy(args, buffer->args, sizeof(args));
    copy->proxy = wl_proxy_marshal_array_flags(buffer->pool->proxy, POOL_CREATE_BUFFER,
        buffer->interface, wl_proxy_get_version(buffer->pool->proxy), 0, args);
    if (!copy->proxy) {
        free(copy);
        return NULL;
    }
    copy->buffer = buffer;
    copy->next = buffer->copies;
    buffer->copies = copy;
    wl_proxy_add_listener(copy->proxy, copy_listener, copy);
    return copy->proxy;
}

static void add_buffer(struct wl_proxy *pool_proxy, struct wl_proxy *proxy,
                       const struct wl_interface *interface, const union wl_argument *args)
{
    struct pool *pool = find_pool(pool_proxy);
    struct buffer *buffer = calloc(1, sizeof(*buffer));

    if (!buffer)
        return;
    if (!pool) {
        pool = calloc(1, sizeof(*pool));
        if (!pool) {
            free(buffer);
            return;
        }
        pool->proxy = pool_proxy;
        pool->next = pools;
        pools = pool;
    }
    pool->buffers++;
    buffer->proxy = proxy;
    buffer->pool = pool;
    buffer->interface = interface;
    memcpy(buffer->args, args, sizeof(buffer->args));
    buffer->next = buffers;
    buffers = buffer;
}

static void remove_buffer(struct buffer *buffer)
{
    struct buffer **b = &buffers;
    struct copy *copy;

    while (*b != buffer)
        b = &(*b)->next;
    *b = buffer->next;
    while ((copy = buffer->copies)) {
        buffer->copies = copy->next;
        send_destroy(copy->proxy, BUFFER_DESTROY);
        free(copy);
    }
    buffer->pool->buffers--;
    drop_pool(buffer->pool);
    free(buffer);
}

/* Every request Xwayland sends comes through here. */
struct wl_proxy *wl_proxy_marshal_flags(struct wl_proxy *proxy, uint32_t opcode,
    const struct wl_interface *interface, uint32_t version, uint32_t flags, ...)
{
    const struct wl_interface *own = interface_of(proxy);
    const char *s = own->methods[opcode].signature;
    union wl_argument args[WL_CLOSURE_MAX_ARGS] = { 0 };
    struct wl_proxy *result;
    struct buffer *buffer;
    struct pool *pool;
    va_list ap;
    int n = 0;

    va_start(ap, flags);
    for (; *s && n < WL_CLOSURE_MAX_ARGS; s++) {
        switch (*s) {
        case 'i': case 'f': case 'h': args[n++].i = va_arg(ap, int32_t); break;
        case 'u': args[n++].u = va_arg(ap, uint32_t); break;
        case 's': args[n++].s = va_arg(ap, const char *); break;
        case 'a': args[n++].a = va_arg(ap, struct wl_array *); break;
        case 'o': case 'n': args[n++].o = va_arg(ap, void *); break;
        default: break; /* a version number or '?' */
        }
    }
    va_end(ap);

    if (opcode == SURFACE_ATTACH && args[0].o && !strcmp(own->name, "wl_surface")) {
        if ((buffer = find_buffer(args[0].o))) {
            struct wl_proxy *copy = new_copy(buffer);
            if (copy)
                args[0].o = copy;
        }
    } else if (opcode == POOL_DESTROY && !strcmp(own->name, "wl_shm_pool")) {
        if ((pool = find_pool(proxy))) {
            pool->destroyed = 1;
            drop_pool(pool);
            return NULL;
        }
    } else if (opcode == BUFFER_DESTROY && !strcmp(own->name, "wl_buffer")) {
        if ((buffer = find_buffer(proxy)))
            remove_buffer(buffer);
    }

    result = wl_proxy_marshal_array_flags(proxy, opcode, interface, version, flags, args);

    if (result && opcode == POOL_CREATE_BUFFER && !strcmp(own->name, "wl_shm_pool"))
        add_buffer(proxy, result, interface, args);
    return result;
}
