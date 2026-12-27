/* Included only by the benchmark build of venus-readback.c. */
#include <string.h>
#include <time.h>
#include <xcb/xcb.h>

static double now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static void report(const char *test, size_t bytes, int frames, double start)
{
    double elapsed = now() - start;
    printf("%-20s %8.3f ms/frame %9.1f MB/s (%d frames)\n",
           test, elapsed * 1000 / frames, bytes * frames / elapsed / 1e6, frames);
}

static void copy_test(const char *test, void *dst, const void *src, size_t bytes)
{
    memcpy(dst, src, bytes);
    double start = now();
    int n = 0;
    do {
        memcpy(dst, src, bytes);
        /* Keep repeated copies observable even under optimization. */
        __asm__ volatile("" ::: "memory");
        ++n;
    } while (now() - start < .4);
    report(test, bytes, n, start);
    if (memcmp(dst, src, bytes)) {
        fprintf(stderr, "%s copy mismatch\n", test);
        exit(1);
    }
}

static void upload(const char *test, unsigned char *src, unsigned char *stage, int width, int height)
{
    xcb_connection_t *c = xcb_connect(NULL, NULL);
    if (xcb_connection_has_error(c)) {
        fprintf(stderr, "Cannot connect to private Xwayland\n");
        exit(1);
    }
    xcb_screen_t *s = xcb_setup_roots_iterator(xcb_get_setup(c)).data;
    if (s->root_depth != 24 || s->width_in_pixels < width || s->height_in_pixels < height) {
        fprintf(stderr, "Unexpected X screen %ux%u depth %u\n",
                s->width_in_pixels, s->height_in_pixels, s->root_depth);
        exit(1);
    }
    xcb_gcontext_t gc = xcb_generate_id(c);
    xcb_create_gc(c, gc, s->root, 0, NULL);
    int stride = width * 4;
    int rows = (xcb_get_maximum_request_length(c) * 4u - 32) / stride;
    if (rows < 1) exit(1);
    double start = 0;
    int n = -3;
    do {
        if (!n) start = now();
        /* Change one pixel per frame and read it back as a server fence. */
        src[0] = (unsigned char)n;
        if (stage) memcpy(stage, src, stride * height);
        for (int y = 0; y < height; y += rows) {
            int h = height - y < rows ? height - y : rows;
            xcb_put_image(c, XCB_IMAGE_FORMAT_Z_PIXMAP, s->root, gc, width, h,
                          0, y, 0, 24, h * stride, (stage ? stage : src) + y * stride);
        }
        xcb_get_image_reply_t *r = xcb_get_image_reply(c,
            xcb_get_image(c, XCB_IMAGE_FORMAT_Z_PIXMAP, s->root, 0, 0, 1, 1, ~0u), NULL);
        xcb_generic_event_t *event;
        while ((event = xcb_poll_for_event(c))) {
            if (!event->response_type) {
                fprintf(stderr, "X11 error %u\n", ((xcb_generic_error_t *)event)->error_code);
                exit(1);
            }
            free(event);
        }
        if (!r || xcb_get_image_data_length(r) < 4 || xcb_get_image_data(r)[0] != src[0]) {
            fprintf(stderr, "X11 pixel check failed\n");
            exit(1);
        }
        free(r);
        ++n;
    } while (n < 5 || now() - start < 1);
    report(test, stride * height, n, start);
    /* The loop checks one pixel. Compare the last whole frame once. */
    for (int y = 0; y < height; y += rows) {
        int h = height - y < rows ? height - y : rows;
        xcb_get_image_reply_t *r = xcb_get_image_reply(c,
            xcb_get_image(c, XCB_IMAGE_FORMAT_Z_PIXMAP, s->root, 0, y, width, h, ~0u), NULL);
        int bad = !r || xcb_get_image_data_length(r) < h * stride;
        for (int i = 0; !bad && i < h * stride; ++i)
            bad = i % 4 != 3 && xcb_get_image_data(r)[i] != src[y * stride + i];
        if (bad) {
            fprintf(stderr, "%s frame mismatch\n", test);
            exit(1);
        }
        free(r);
    }
    xcb_disconnect(c);
}

static void transfers(void *mapped, int width, int height)
{
    size_t bytes = width * height * 4;
    unsigned char *ram = malloc(bytes), *dst = malloc(bytes);
    if (!ram || !dst) exit(1);
    for (size_t i = 0; i < bytes; ++i) ram[i] = (i / 4) ^ (i / 1024);
    copy_test("RAM -> RAM", dst, ram, bytes);
    copy_test("RAM -> Venus", mapped, ram, bytes);
    memset(dst, 0, bytes);
    copy_test("Venus -> RAM", dst, mapped, bytes);
    upload("RAM -> X11", ram, NULL, width, height);
    upload("Venus -> X11", mapped, NULL, width, height);
    upload("Venus -> RAM -> X11", mapped, dst, width, height);
    free(dst);
    free(ram);
}
