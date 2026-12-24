#!/usr/bin/env bash
# microvm/build-sommelier.sh [DEST_PATH]
#
# Build ChromiumOS sommelier from a pinned upstream commit with explicit guest
# paths for openSUSE Tumbleweed (overriding ChromeOS /opt/google defaults).
# Default output: ~/.local/lib/sandbox-game/sommelier
set -euo pipefail

SOMMELIER_REPO="https://chromium.googlesource.com/chromiumos/platform2"
SOMMELIER_COMMIT="6a1b89b982c5a18a11775ebfd599992ac3fa0204"
DEST="${1:-${HOME}/.local/lib/sandbox-game/sommelier}"

for tool in git meson ninja g++ pkg-config wayland-scanner python3; do
    command -v "$tool" >/dev/null || {
        echo "build-sommelier.sh: missing required tool: $tool" >&2
        exit 1
    }
done
python3 -I -c 'import jinja2' 2>/dev/null || {
    echo "build-sommelier.sh: missing python3 jinja2 (openSUSE: zypper in python3-Jinja2)" >&2
    exit 1
}

WORK="$(mktemp -d -t sommelier-build-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

git init -q "$WORK/src"
git -C "$WORK/src" remote add origin "$SOMMELIER_REPO"
git -C "$WORK/src" config core.sparseCheckout true
printf 'vm_tools/sommelier/\n' > "$WORK/src/.git/info/sparse-checkout"
git -C "$WORK/src" fetch --depth=1 --filter=blob:none origin "$SOMMELIER_COMMIT"
git -C "$WORK/src" checkout -q FETCH_HEAD

# 1. libkrun 1.19.7 advertises VIRTIO_GPU_F_BLOB_ALIGNMENT (page size) and Linux
#    7.x virtio-gpu enforces IS_ALIGNED(size, blob_alignment) in verify_blob().
#    Host Wayland compositors (e.g. gamescope/wlroots) send non-page-aligned shmem
#    fds like zwp_linux_dmabuf_feedback_v1 format_table and XKB keymaps; round
#    drm_rc_blob.size up to PAGE_SIZE so RESOURCE_CREATE_BLOB does not return EINVAL.
# 2. Strict xdg-shell compositors (wlroots/gamescope, Mutter) kill clients that
#    commit a buffer on an xdg_surface before its initial configure has been
#    received and acked ("xdg_surface has never been configured"). Defer buffer
#    commits on newly created Xwayland xdg_surfaces until after the first ack.
# 3. Packaged gamescope (3.16.x) ignores xdg_toplevel.set_fullscreen /
#    set_maximized requests on --expose-wayland clients and never replies with a
#    resized xdg_toplevel.configure(W, H), leaving X11 fullscreen games stuck at
#    their initial windowed size (e.g. 1272x686 cropping a 1920x1080 frame).
#    Schedule a wl_display_sync round-trip barrier after fullscreen/maximize
#    requests on non-Aura compositors: if the host compositor sent a sized
#    xdg_toplevel.configure(W, H) (e.g. GNOME Mutter, KWin), do nothing; if it
#    did not (e.g. gamescope 3.16.x), apply output-sized X11 geometry locally.
# 4. Make --direct-scale safe and accurate on non-ChromeOS Wayland compositors
#    (GNOME Mutter, KWin, Sway, gamescope): fall back cleanly when the host
#    lacks wp_viewporter or zxdg_output_manager_v1 (e.g. gamescope), wait for
#    zxdg_output.logical_size before publishing virtual output dimensions,
#    handle v1/v2 zxdg_output.done and late zxdg_output_manager_v1 binding,
#    push updated virt_x coordinates to all outputs so multi-monitor setups do
#    not stack at (0, 0), reset stale per-window fractional scale on new
#    compositor configures, and place fullscreen windows at output origin even
#    when P_POSITION/US_POSITION was set in windowed mode.
# 5. Handle wl_output.release (since version 3). Upstream creates wl_output
#    without an implementation, so libwayland disconnects a client that sends
#    it. libdecor's plugins do when a global is missing, as wl_subcompositor
#    is under gamescope, which took native Wayland games down with them.
#    Outputs can now go before the client does: forget the released one, and
#    ignore enter/leave events already on their way for it (NULL output).
python3 -I - "$WORK/src/vm_tools/sommelier" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])

def patch_once(rel_path: str, old: str, new: str) -> None:
    p = root / rel_path
    src = p.read_text()
    n = src.count(old)
    assert n == 1, f"{rel_path}: expected 1 match, found {n} for:\n{old!r}"
    p.write_text(src.replace(old, new, 1))

patch_once(
    "virtualization/virtgpu_channel.cc",
    "  drm_rc_blob.size = size;\n",
    "  drm_rc_blob.size = size ? ((size + PAGE_SIZE - 1) & ~(uint64_t)(PAGE_SIZE - 1)) : PAGE_SIZE;\n",
)

patch_once(
    "sommelier-window.h",
    "  struct xdg_surface* xdg_surface = nullptr;\n",
    "  bool xdg_configured = false;\n"
    "  bool deferred_commit = false;\n"
    "  bool has_saved_geometry = false;\n"
    "  int saved_x = 0;\n"
    "  int saved_y = 0;\n"
    "  int saved_width = 0;\n"
    "  int saved_height = 0;\n"
    "  uint32_t sized_configure_count = 0;\n"
    "  uint32_t fullscreen_sync_configure_count = 0;\n"
    "  struct wl_callback* fullscreen_sync_cb = nullptr;\n"
    "  struct xdg_surface* xdg_surface = nullptr;\n",
)

patch_once(
    "sommelier-window.h",
    "void sl_configure_window(struct sl_window* window);\n",
    "void sl_configure_window(struct sl_window* window);\n"
    "void sl_schedule_local_fullscreen_fallback(struct sl_context* ctx,\n"
    "                                           struct sl_window* window);\n",
)

patch_once(
    "sommelier.h",
    "struct sl_host_output;\n",
    "struct sl_host_output;\n"
    "struct sl_host_buffer;\n",
)

patch_once(
    "sommelier.h",
    "  struct wl_buffer* proxy_buffer;\n",
    "  struct wl_buffer* proxy_buffer;\n"
    "  struct wl_buffer* last_attached_buffer;\n"
    "  WeakResourcePtr<sl_host_buffer> last_attached_host_buffer;\n"
    "  bool detached_before_configure;\n",
)

patch_once(
    "sommelier.h",
    "struct sl_data_source_send_request {\n",
    "static inline struct wl_buffer* sl_host_surface_last_buffer(\n"
    "    struct sl_host_surface* host) {\n"
    "  if (host->last_attached_buffer) {\n"
    "    return host->last_attached_buffer;\n"
    "  }\n"
    "  return host->last_attached_host_buffer\n"
    "             ? host->last_attached_host_buffer->proxy\n"
    "             : nullptr;\n"
    "}\n\n"
    "struct sl_data_source_send_request {\n",
)

patch_once(
    "sommelier.h",
    "void sl_output_send_host_output_state(struct sl_host_output* host);\n",
    "void sl_output_send_host_output_state(struct sl_host_output* host);\n"
    "void sl_output_bind_xdg_output(struct sl_host_output* host);\n",
)

patch_once(
    "sommelier-output.cc",
    "  sl_output_get_logical_dimensions(host, /*rotated=*/false, &logical_width,\n"
    "                                   &logical_height);\n",
    "  sl_output_get_logical_dimensions(host, /*rotated=*/false, &logical_width,\n"
    "                                   &logical_height);\n"
    "  if (logical_width <= 0 || logical_height <= 0) {\n"
    "    logical_width = virtual_width;\n"
    "    logical_height = virtual_height;\n"
    "  }\n",
)

patch_once(
    "sommelier-output.cc",
    "  if (host->ctx->use_direct_scale) {\n"
    "    sl_output_init_dimensions_direct(host, &scale, &virt_physical_width,\n"
    "                                     &virt_physical_height, &virt_width,\n"
    "                                     &virt_height);\n"
    "  } else {\n"
    "    sl_output_get_dimensions_original(host, &scale, &virt_physical_width,\n"
    "                                      &virt_physical_height, &virt_width,\n"
    "                                      &virt_height);\n"
    "  }\n",
    "  if (host->ctx->use_direct_scale && host->ctx->viewporter &&\n"
    "      host->ctx->xdg_output_manager && !host->expecting_logical_size) {\n"
    "    sl_output_init_dimensions_direct(host, &scale, &virt_physical_width,\n"
    "                                     &virt_physical_height, &virt_width,\n"
    "                                     &virt_height);\n"
    "  } else {\n"
    "    sl_output_get_dimensions_original(host, &scale, &virt_physical_width,\n"
    "                                      &virt_physical_height, &virt_width,\n"
    "                                      &virt_height);\n"
    "    host->virt_scale_x = 1.0;\n"
    "    host->virt_scale_y = 1.0;\n"
    "    host->xdg_scale_x = 1.0;\n"
    "    host->xdg_scale_y = 1.0;\n"
    "    if (host->internal) {\n"
    "      host->ctx->virt_scale_x = 1.0;\n"
    "      host->ctx->virt_scale_y = 1.0;\n"
    "      host->ctx->xdg_scale_x = 1.0;\n"
    "      host->ctx->xdg_scale_y = 1.0;\n"
    "    }\n"
    "  }\n",
)

patch_once(
    "sommelier-output.cc",
    "  // Early out if scale is expected but not yet know.\n"
    "  if (host->expecting_scale) {\n"
    "    return;\n"
    "  }\n\n"
    "  // Recalculate according to any information that's been modified.\n"
    "  sl_output_calculate_virtual_dimensions(host);\n"
    "  // Shift all outputs that are to the right of host to the right if needed.\n"
    "  sl_output_update_output_x(host->ctx);\n"
    "  sl_output_send_host_output_state(host);\n",
    "  // Early out if scale or xdg_output logical size is expected but not yet known.\n"
    "  if (host->expecting_scale || host->expecting_logical_size) {\n"
    "    return;\n"
    "  }\n\n"
    "  // Recalculate according to any information that's been modified.\n"
    "  sl_output_calculate_virtual_dimensions(host);\n"
    "  // Shift all outputs that are to the right of host to the right if needed.\n"
    "  sl_output_update_output_x(host->ctx);\n"
    "  for (auto o : host->ctx->host_outputs) {\n"
    "    if (!o->expecting_scale && !o->expecting_logical_size &&\n"
    "        o->virt_rotated_width > 0 && o->virt_rotated_height > 0) {\n"
    "      sl_output_send_host_output_state(o);\n"
    "    }\n"
    "  }\n",
)

patch_once(
    "sommelier-output.cc",
    "  if (host->aura_output) {\n"
    "    zaura_output_destroy(host->aura_output);\n"
    "  }\n",
    "  if (host->zxdg_output) {\n"
    "    zxdg_output_v1_destroy(host->zxdg_output);\n"
    "  }\n"
    "  if (host->aura_output) {\n"
    "    zaura_output_destroy(host->aura_output);\n"
    "  }\n",
)

patch_once(
    "sommelier-output.cc",
    "static const struct zxdg_output_v1_listener sl_xdg_output_listener = {\n"
    "    sl_xdg_output_logical_position, sl_xdg_output_logical_size,\n"
    "    /*done=*/DoNothing,\n"
    "    /*name=*/DoNothing, /*desc=*/DoNothing};\n",
    "static void sl_xdg_output_done(void* data,\n"
    "                               struct zxdg_output_v1* zxdg_output_v1) {\n"
    "  struct sl_host_output* host = static_cast<sl_host_output*>(\n"
    "      zxdg_output_v1_get_user_data(zxdg_output_v1));\n"
    "  if (!host->expecting_scale && !host->expecting_logical_size) {\n"
    "    sl_output_calculate_virtual_dimensions(host);\n"
    "    sl_output_update_output_x(host->ctx);\n"
    "    for (auto o : host->ctx->host_outputs) {\n"
    "      if (!o->expecting_scale && !o->expecting_logical_size &&\n"
    "          o->virt_rotated_width > 0 && o->virt_rotated_height > 0) {\n"
    "        sl_output_send_host_output_state(o);\n"
    "      }\n"
    "    }\n"
    "  }\n"
    "}\n\n"
    "static const struct zxdg_output_v1_listener sl_xdg_output_listener = {\n"
    "    sl_xdg_output_logical_position, sl_xdg_output_logical_size,\n"
    "    sl_xdg_output_done,\n"
    "    /*name=*/DoNothing, /*desc=*/DoNothing};\n\n"
    "void sl_output_bind_xdg_output(struct sl_host_output* host) {\n"
    "  if (!host->ctx->xdg_output_manager || host->zxdg_output) {\n"
    "    return;\n"
    "  }\n"
    "  host->expecting_logical_size = true;\n"
    "  host->zxdg_output = zxdg_output_manager_v1_get_xdg_output(\n"
    "      host->ctx->xdg_output_manager->internal, host->proxy);\n"
    "  zxdg_output_v1_add_listener(host->zxdg_output, &sl_xdg_output_listener,\n"
    "                              host);\n"
    "}\n",
)

patch_once(
    "sommelier-output.cc",
    "  host->expecting_scale = 0;\n"
    "  host->expecting_logical_size = false;\n"
    "  ctx->host_outputs.push_back(host);\n",
    "  host->zxdg_output = nullptr;\n"
    "  host->virt_scale_x = 1.0;\n"
    "  host->virt_scale_y = 1.0;\n"
    "  host->xdg_scale_x = 1.0;\n"
    "  host->xdg_scale_y = 1.0;\n"
    "  host->expecting_scale = 0;\n"
    "  host->expecting_logical_size = false;\n"
    "  ctx->host_outputs.push_back(host);\n",
)

patch_once(
    "sommelier-output.cc",
    "  if (ctx->xdg_output_manager) {\n"
    "    host->expecting_logical_size = true;\n"
    "    host->zxdg_output = zxdg_output_manager_v1_get_xdg_output(\n"
    "        ctx->xdg_output_manager->internal, host->proxy);\n"
    "    zxdg_output_v1_add_listener(host->zxdg_output, &sl_xdg_output_listener,\n"
    "                                host);\n"
    "  }\n",
    "  sl_output_bind_xdg_output(host);\n",
)

patch_once(
    "sommelier-output.cc",
    "  host->ctx->host_outputs.erase(pointer);\n"
    "  free(host->make);\n",
    "  host->ctx->host_outputs.erase(pointer);\n"
    "  struct sl_output* output;\n"
    "  wl_list_for_each(output, &host->ctx->outputs, link) {\n"
    "    if (output->host_output == host) {\n"
    "      output->host_output = nullptr;\n"
    "    }\n"
    "  }\n"
    "  free(host->make);\n",
)

patch_once(
    "sommelier-output.cc",
    "static void sl_bind_host_output(struct wl_client* client,\n",
    "static void sl_output_release(struct wl_client* client,\n"
    "                              struct wl_resource* resource) {\n"
    "  wl_resource_destroy(resource);\n"
    "}\n\n"
    "static const struct wl_output_interface sl_output_implementation = {\n"
    "    sl_output_release};\n\n"
    "static void sl_bind_host_output(struct wl_client* client,\n",
)

patch_once(
    "sommelier-output.cc",
    "  wl_resource_set_implementation(host->resource, nullptr, host,\n"
    "                                 sl_destroy_host_output);\n",
    "  wl_resource_set_implementation(host->resource, &sl_output_implementation,\n"
    "                                 host, sl_destroy_host_output);\n",
)

for event in ("enter", "leave"):
    patch_once(
        "compositor/sommelier-compositor.cc",
        f"  TRACE_EVENT(\"surface\", \"sl_surface_{event}\");\n",
        f"  TRACE_EVENT(\"surface\", \"sl_surface_{event}\");\n"
        "  if (!output) {\n"
        "    return;  // Released by the client while the event was on its way.\n"
        "  }\n",
    )

patch_once(
    "sommelier-transform.cc",
    "    double x_whole = (surface && surface->scale_round_on_x) ? lround(input_x)\n"
    "                                                            : trunc(input_x);\n\n"
    "    double y_whole = (surface && surface->scale_round_on_y) ? lround(input_y)\n"
    "                                                            : trunc(input_y);\n",
    "    double x_whole = (surface && surface->scale_round_on_x) ||\n"
    "                             fabs(input_x - round(input_x)) < 1e-6\n"
    "                         ? lround(input_x)\n"
    "                         : trunc(input_x);\n\n"
    "    double y_whole = (surface && surface->scale_round_on_y) ||\n"
    "                             fabs(input_y - round(input_y)) < 1e-6\n"
    "                         ? lround(input_y)\n"
    "                         : trunc(input_y);\n",
)

patch_once(
    "sommelier-transform.cc",
    "    double x_whole = trunc(static_cast<double>(*x) / scale_x);\n"
    "    double y_whole = trunc(static_cast<double>(*y) / scale_y);\n\n"
    "    *x = static_cast<int32_t>(x_whole);\n"
    "    *y = static_cast<int32_t>(y_whole);\n",
    "    double raw_x = static_cast<double>(*x) / scale_x;\n"
    "    double raw_y = static_cast<double>(*y) / scale_y;\n"
    "    double x_whole =\n"
    "        fabs(raw_x - round(raw_x)) < 1e-6 ? lround(raw_x) : trunc(raw_x);\n"
    "    double y_whole =\n"
    "        fabs(raw_y - round(raw_y)) < 1e-6 ? lround(raw_y) : trunc(raw_y);\n\n"
    "    *x = static_cast<int32_t>(x_whole);\n"
    "    *y = static_cast<int32_t>(y_whole);\n",
)

patch_once(
    "sommelier-window.cc",
    "    if (paired_surface && paired_surface->has_own_scale) {\n"
    "      if (width != paired_surface->cached_logical_width ||\n"
    "          height != paired_surface->cached_logical_height) {\n"
    "        sl_transform_try_window_scale(window->ctx, paired_surface,\n"
    "                                      window->width, window->height);\n"
    "      }\n"
    "    }\n"
    "    sl_transform_host_to_guest(window->ctx, window->paired_surface,\n"
    "                               &width_in_pixels, &height_in_pixels);\n",
    "    if (paired_surface && paired_surface->has_own_scale) {\n"
    "      if (width != paired_surface->cached_logical_width ||\n"
    "          height != paired_surface->cached_logical_height) {\n"
    "        sl_transform_reset_surface_scale(window->ctx, paired_surface);\n"
    "      }\n"
    "    }\n"
    "    sl_transform_host_to_guest(window->ctx, window->paired_surface,\n"
    "                               &width_in_pixels, &height_in_pixels);\n"
    "    const sl_host_output* cfg_output =\n"
    "        paired_surface && paired_surface->output\n"
    "            ? paired_surface->output.get()\n"
    "            : (!window->ctx->host_outputs.empty() ? window->ctx->host_outputs[0]\n"
    "                                                  : nullptr);\n"
    "    if (window->ctx->use_direct_scale && cfg_output &&\n"
    "        cfg_output->logical_width > 0 && cfg_output->logical_height > 0 &&\n"
    "        width == cfg_output->logical_width &&\n"
    "        height == cfg_output->logical_height) {\n"
    "      width_in_pixels = cfg_output->virt_rotated_width;\n"
    "      height_in_pixels = cfg_output->virt_rotated_height;\n"
    "    }\n",
)

patch_once(
    "sommelier-window.cc",
    "  } else if (!(window->size_flags & (US_POSITION | P_POSITION))) {\n"
    "    uint32_t new_x = 0;\n"
    "    uint32_t new_y = 0;\n\n"
    "    const sl_host_output* output =\n"
    "        window->paired_surface ? window->paired_surface->output.get() : nullptr;\n",
    "  } else if (!window->ctx->aura_shell && window->fullscreen) {\n"
    "    const sl_host_output* output =\n"
    "        window->paired_surface ? window->paired_surface->output.get() : nullptr;\n"
    "    if (!output && !window->ctx->host_outputs.empty()) {\n"
    "      output = window->ctx->host_outputs[0];\n"
    "    }\n"
    "    uint32_t new_x = output ? output->virt_x : 0;\n"
    "    uint32_t new_y = output ? output->virt_y : 0;\n"
    "    window->next_config.mask |= XCB_CONFIG_WINDOW_X | XCB_CONFIG_WINDOW_Y;\n"
    "    window->next_config.values[mut_config_idx++] = new_x;\n"
    "    window->next_config.values[mut_config_idx++] = new_y;\n"
    "  } else if (!(window->size_flags & (US_POSITION | P_POSITION))) {\n"
    "    uint32_t new_x = 0;\n"
    "    uint32_t new_y = 0;\n\n"
    "    const sl_host_output* output =\n"
    "        window->paired_surface ? window->paired_surface->output.get() : nullptr;\n",
)

patch_once(
    "sommelier.cc",
    "    ctx->xdg_output_manager = output_manager;\n",
    "    ctx->xdg_output_manager = output_manager;\n"
    "    for (auto o : ctx->host_outputs) {\n"
    "      sl_output_bind_xdg_output(o);\n"
    "    }\n",
)

patch_once(
    "sommelier.cc",
    "  // Scale affects output state. Send updated output state to xwayland.\n"
    "  for (auto output : ctx->host_outputs) {\n"
    "    sl_output_calculate_virtual_dimensions(output);\n"
    "  }\n"
    "  sl_output_update_output_x(ctx);\n"
    "  for (auto output : ctx->host_outputs) {\n"
    "    sl_output_send_host_output_state(output);\n"
    "  }\n",
    "  // Scale affects output state. Send updated output state to xwayland.\n"
    "  for (auto output : ctx->host_outputs) {\n"
    "    if (!output->expecting_scale && !output->expecting_logical_size) {\n"
    "      sl_output_calculate_virtual_dimensions(output);\n"
    "    }\n"
    "  }\n"
    "  sl_output_update_output_x(ctx);\n"
    "  for (auto output : ctx->host_outputs) {\n"
    "    if (!output->expecting_scale && !output->expecting_logical_size &&\n"
    "        output->virt_rotated_width > 0 && output->virt_rotated_height > 0) {\n"
    "      sl_output_send_host_output_state(output);\n"
    "    }\n"
    "  }\n",
)

patch_once(
    "sommelier-window.cc",
    "  if (window->managed && host_surface) {\n",
    "  if (window->managed && host_surface &&\n"
    "      (window->xdg_configured || window->pending_config.mask)) {\n",
)

patch_once(
    "sommelier-window.cc",
    "  if (window->xdg_surface) {\n"
    "    xdg_surface_ack_configure(window->xdg_surface,\n"
    "                              window->pending_config.serial);\n"
    "  }\n",
    "  if (window->xdg_surface) {\n"
    "    xdg_surface_ack_configure(window->xdg_surface,\n"
    "                              window->pending_config.serial);\n"
    "    window->xdg_configured = true;\n"
    "  }\n",
)

patch_once(
    "sommelier-window.cc",
    "    sl_configure_window(window);\n"
    "    if (sl_process_pending_configure_acks(window, host_surface) &&\n"
    "        host_surface) {\n"
    "      wl_surface_commit(host_surface->proxy);\n"
    "      if (host_surface->contents_width && host_surface->contents_height) {\n"
    "        window->realized = 1;\n"
    "      }\n"
    "    }\n",
    "    sl_configure_window(window);\n"
    "    int acked = sl_process_pending_configure_acks(window, host_surface);\n"
    "    if (host_surface && window->xdg_configured &&\n"
    "        (acked || window->deferred_commit)) {\n"
    "      if (host_surface->detached_before_configure) {\n"
    "        struct wl_buffer* last_buf = sl_host_surface_last_buffer(host_surface);\n"
    "        if (last_buf) {\n"
    "          wl_surface_attach(host_surface->proxy,\n"
    "                            last_buf,\n"
    "                            host_surface->contents_x_offset,\n"
    "                            host_surface->contents_y_offset);\n"
    "        }\n"
    "        host_surface->detached_before_configure = false;\n"
    "      }\n"
    "      window->deferred_commit = false;\n"
    "      wl_surface_commit(host_surface->proxy);\n"
    "      if (host_surface->contents_width && host_surface->contents_height) {\n"
    "        window->realized = 1;\n"
    "      }\n"
    "    }\n",
)

patch_once(
    "sommelier-window.cc",
    "  if (width && height) {\n",
    "  if (width && height) {\n"
    "    window->sized_configure_count++;\n",
)

patch_once(
    "sommelier-window.cc",
    "    if (window->xdg_surface) {\n"
    "      xdg_surface_destroy(window->xdg_surface);\n"
    "      window->xdg_surface = nullptr;\n"
    "    }\n"
    "    window->realized = 0;\n",
    "    if (window->fullscreen_sync_cb) {\n"
    "      wl_callback_destroy(window->fullscreen_sync_cb);\n"
    "      window->fullscreen_sync_cb = nullptr;\n"
    "    }\n"
    "    if (window->xdg_surface) {\n"
    "      xdg_surface_destroy(window->xdg_surface);\n"
    "      window->xdg_surface = nullptr;\n"
    "    }\n"
    "    window->xdg_configured = false;\n"
    "    window->deferred_commit = false;\n"
    "    window->realized = 0;\n",
)

patch_once(
    "sommelier-window.cc",
    "  if (!window->xdg_surface) {\n"
    "    window->xdg_surface = xdg_wm_base_get_xdg_surface(ctx->xdg_shell->internal,\n"
    "                                                      host_surface->proxy);\n"
    "    xdg_surface_add_listener(window->xdg_surface,\n"
    "                             &sl_internal_xdg_surface_listener, window);\n"
    "  }\n",
    "  bool created_xdg_surface = false;\n"
    "  if (!window->xdg_surface) {\n"
    "    window->xdg_surface = xdg_wm_base_get_xdg_surface(ctx->xdg_shell->internal,\n"
    "                                                      host_surface->proxy);\n"
    "    xdg_surface_add_listener(window->xdg_surface,\n"
    "                             &sl_internal_xdg_surface_listener, window);\n"
    "    window->xdg_configured = false;\n"
    "    window->deferred_commit = false;\n"
    "    created_xdg_surface = true;\n"
    "  }\n",
)

patch_once(
    "sommelier-window.cc",
    "  // Drain all satisfiable pending configures before committing so the host\n",
    "  if (created_xdg_surface) {\n"
    "    if (sl_host_surface_last_buffer(host_surface)) {\n"
    "      wl_surface_attach(host_surface->proxy, nullptr, 0, 0);\n"
    "      host_surface->detached_before_configure = true;\n"
    "      window->deferred_commit = true;\n"
    "    }\n"
    "    wl_surface_commit(host_surface->proxy);\n"
    "    if (window->fullscreen || window->maximized) {\n"
    "      sl_schedule_local_fullscreen_fallback(ctx, window);\n"
    "    }\n"
    "    return;\n"
    "  }\n"
    "  if (!window->xdg_configured) {\n"
    "    return;\n"
    "  }\n\n"
    "  // Drain all satisfiable pending configures before committing so the host\n",
)

patch_once(
    "sommelier.cc",
    "  if (window->xdg_popup) {\n",
    "  if (window->fullscreen_sync_cb) {\n"
    "    wl_callback_destroy(window->fullscreen_sync_cb);\n"
    "    window->fullscreen_sync_cb = nullptr;\n"
    "  }\n"
    "  if (window->xdg_popup) {\n",
)

patch_once(
    "sommelier.cc",
    "      xdg_surface_ack_configure(window->xdg_surface,\n"
    "                                window->pending_config.serial);\n"
    "      window->pending_config.serial = 0;\n",
    "      xdg_surface_ack_configure(window->xdg_surface,\n"
    "                                window->pending_config.serial);\n"
    "      window->xdg_configured = true;\n"
    "      window->pending_config.serial = 0;\n",
)

patch_once(
    "sommelier.cc",
    "      xdg_surface_ack_configure(window->xdg_surface,\n"
    "                                window->next_config.serial);\n"
    "      window->next_config.serial = 0;\n",
    "      xdg_surface_ack_configure(window->xdg_surface,\n"
    "                                window->next_config.serial);\n"
    "      window->xdg_configured = true;\n"
    "      window->next_config.serial = 0;\n",
)

patch_once(
    "sommelier.cc",
    "void sl_handle_client_message(struct sl_context* ctx,\n",
    "static void sl_apply_local_fullscreen_geometry(struct sl_context* ctx,\n"
    "                                               struct sl_window* window,\n"
    "                                               bool fill) {\n"
    "  if (ctx->aura_shell || !window->managed) {\n"
    "    return;\n"
    "  }\n"
    "  if (fill) {\n"
    "    if (!window->has_saved_geometry) {\n"
    "      window->saved_x = window->x;\n"
    "      window->saved_y = window->y;\n"
    "      window->saved_width = window->width;\n"
    "      window->saved_height = window->height;\n"
    "      window->has_saved_geometry = true;\n"
    "    }\n"
    "    int32_t target_x = 0;\n"
    "    int32_t target_y = 0;\n"
    "    int32_t target_w = ctx->screen->width_in_pixels;\n"
    "    int32_t target_h = ctx->screen->height_in_pixels;\n"
    "    const sl_host_output* output =\n"
    "        window->paired_surface ? window->paired_surface->output.get() : nullptr;\n"
    "    if (!output && !ctx->host_outputs.empty()) {\n"
    "      output = ctx->host_outputs[0];\n"
    "    }\n"
    "    if (output && output->virt_rotated_width > 0 &&\n"
    "        output->virt_rotated_height > 0) {\n"
    "      target_x = output->virt_x;\n"
    "      target_y = output->virt_y;\n"
    "      target_w = output->virt_rotated_width;\n"
    "      target_h = output->virt_rotated_height;\n"
    "    }\n"
    "    window->x = target_x;\n"
    "    window->y = target_y;\n"
    "    window->width = target_w;\n"
    "    window->height = target_h;\n"
    "    window->border_width = 0;\n"
    "  } else if (window->has_saved_geometry) {\n"
    "    window->x = window->saved_x;\n"
    "    window->y = window->saved_y;\n"
    "    window->width = window->saved_width;\n"
    "    window->height = window->saved_height;\n"
    "    window->has_saved_geometry = false;\n"
    "  }\n"
    "  if (window->frame_id != XCB_WINDOW_NONE) {\n"
    "    uint32_t frame_values[5] = {\n"
    "        static_cast<uint32_t>(window->x),\n"
    "        static_cast<uint32_t>(window->y),\n"
    "        static_cast<uint32_t>(window->width),\n"
    "        static_cast<uint32_t>(window->height),\n"
    "        static_cast<uint32_t>(window->border_width),\n"
    "    };\n"
    "    xcb()->configure_window(\n"
    "        ctx->connection, window->frame_id,\n"
    "        XCB_CONFIG_WINDOW_X | XCB_CONFIG_WINDOW_Y | XCB_CONFIG_WINDOW_WIDTH |\n"
    "            XCB_CONFIG_WINDOW_HEIGHT | XCB_CONFIG_WINDOW_BORDER_WIDTH,\n"
    "        frame_values);\n"
    "    uint32_t child_values[5] = {\n"
    "        0,\n"
    "        0,\n"
    "        static_cast<uint32_t>(window->width),\n"
    "        static_cast<uint32_t>(window->height),\n"
    "        static_cast<uint32_t>(window->border_width),\n"
    "    };\n"
    "    xcb()->configure_window(\n"
    "        ctx->connection, window->id,\n"
    "        XCB_CONFIG_WINDOW_X | XCB_CONFIG_WINDOW_Y | XCB_CONFIG_WINDOW_WIDTH |\n"
    "            XCB_CONFIG_WINDOW_HEIGHT | XCB_CONFIG_WINDOW_BORDER_WIDTH,\n"
    "        child_values);\n"
    "    sl_send_configure_notify(window);\n"
    "  }\n"
    "  uint32_t states[4];\n"
    "  int state_idx = 0;\n"
    "  if (window->fullscreen) {\n"
    "    states[state_idx++] = ctx->atoms[ATOM_NET_WM_STATE_FULLSCREEN].value;\n"
    "  }\n"
    "  if (window->maximized) {\n"
    "    states[state_idx++] = ctx->atoms[ATOM_NET_WM_STATE_MAXIMIZED_VERT].value;\n"
    "    states[state_idx++] = ctx->atoms[ATOM_NET_WM_STATE_MAXIMIZED_HORZ].value;\n"
    "  }\n"
    "  if (window->activated) {\n"
    "    states[state_idx++] = ctx->atoms[ATOM_NET_WM_STATE_FOCUSED].value;\n"
    "  }\n"
    "  xcb()->change_property(ctx->connection, XCB_PROP_MODE_REPLACE, window->id,\n"
    "                         ctx->atoms[ATOM_NET_WM_STATE].value, XCB_ATOM_ATOM, 32,\n"
    "                         state_idx, states);\n"
    "  xcb_flush(ctx->connection);\n"
    "}\n\n"
    "static void sl_fullscreen_sync_done(void* data,\n"
    "                                    struct wl_callback* callback,\n"
    "                                    uint32_t callback_data) {\n"
    "  UNUSED(callback_data);\n"
    "  struct sl_window* window = static_cast<sl_window*>(data);\n"
    "  if (window->fullscreen_sync_cb == callback) {\n"
    "    window->fullscreen_sync_cb = nullptr;\n"
    "  }\n"
    "  wl_callback_destroy(callback);\n"
    "  if (window->sized_configure_count == window->fullscreen_sync_configure_count) {\n"
    "    sl_apply_local_fullscreen_geometry(\n"
    "        window->ctx, window, window->fullscreen || window->maximized);\n"
    "  }\n"
    "}\n\n"
    "static const struct wl_callback_listener sl_fullscreen_sync_listener = {\n"
    "    sl_fullscreen_sync_done};\n\n"
    "void sl_schedule_local_fullscreen_fallback(struct sl_context* ctx,\n"
    "                                           struct sl_window* window) {\n"
    "  if (ctx->aura_shell || !window->managed || !window->xdg_toplevel ||\n"
    "      !ctx->display) {\n"
    "    return;\n"
    "  }\n"
    "  if (window->fullscreen_sync_cb) {\n"
    "    wl_callback_destroy(window->fullscreen_sync_cb);\n"
    "    window->fullscreen_sync_cb = nullptr;\n"
    "  }\n"
    "  window->fullscreen_sync_configure_count = window->sized_configure_count;\n"
    "  window->fullscreen_sync_cb = wl_display_sync(ctx->display);\n"
    "  wl_callback_add_listener(window->fullscreen_sync_cb,\n"
    "                           &sl_fullscreen_sync_listener, window);\n"
    "}\n\n"
    "void sl_handle_client_message(struct sl_context* ctx,\n",
)

patch_once(
    "sommelier.cc",
    "            if (window->xdg_toplevel && !window->iconified) {\n"
    "              xdg_toplevel_set_fullscreen(window->xdg_toplevel, nullptr);\n"
    "            } else {\n"
    "              window->pending_fullscreen_change = true;\n"
    "            }\n",
    "            if (window->xdg_toplevel && !window->iconified) {\n"
    "              xdg_toplevel_set_fullscreen(window->xdg_toplevel, nullptr);\n"
    "              sl_schedule_local_fullscreen_fallback(ctx, window);\n"
    "            } else {\n"
    "              window->pending_fullscreen_change = true;\n"
    "            }\n",
)

patch_once(
    "sommelier.cc",
    "            if (window->xdg_toplevel && !window->iconified) {\n"
    "              xdg_toplevel_unset_fullscreen(window->xdg_toplevel);\n"
    "            } else {\n"
    "              window->pending_fullscreen_change = true;\n"
    "            }\n",
    "            if (window->xdg_toplevel && !window->iconified) {\n"
    "              xdg_toplevel_unset_fullscreen(window->xdg_toplevel);\n"
    "              sl_schedule_local_fullscreen_fallback(ctx, window);\n"
    "            } else {\n"
    "              window->pending_fullscreen_change = true;\n"
    "            }\n",
)

patch_once(
    "sommelier.cc",
    "          if (window->xdg_toplevel && !window->iconified) {\n"
    "            xdg_toplevel_set_maximized(window->xdg_toplevel);\n"
    "          } else {\n"
    "            window->pending_maximized_change = true;\n"
    "          }\n",
    "          if (window->xdg_toplevel && !window->iconified) {\n"
    "            xdg_toplevel_set_maximized(window->xdg_toplevel);\n"
    "            sl_schedule_local_fullscreen_fallback(ctx, window);\n"
    "          } else {\n"
    "            window->pending_maximized_change = true;\n"
    "          }\n",
)

patch_once(
    "sommelier.cc",
    "          if (window->xdg_toplevel && !window->iconified) {\n"
    "            xdg_toplevel_unset_maximized(window->xdg_toplevel);\n"
    "          } else {\n"
    "            window->pending_maximized_change = true;\n"
    "          }\n",
    "          if (window->xdg_toplevel && !window->iconified) {\n"
    "            xdg_toplevel_unset_maximized(window->xdg_toplevel);\n"
    "            sl_schedule_local_fullscreen_fallback(ctx, window);\n"
    "          } else {\n"
    "            window->pending_maximized_change = true;\n"
    "          }\n",
)

patch_once(
    "compositor/sommelier-compositor.cc",
    "static void sl_output_buffer_destroy(struct sl_output_buffer* buffer) {\n"
    "  wl_buffer_destroy(buffer->internal);\n",
    "static void sl_output_buffer_destroy(struct sl_output_buffer* buffer) {\n"
    "  if (buffer->surface && buffer->surface->last_attached_buffer == buffer->internal) {\n"
    "    buffer->surface->last_attached_buffer = nullptr;\n"
    "  }\n"
    "  wl_buffer_destroy(buffer->internal);\n",
)

patch_once(
    "compositor/sommelier-compositor.cc",
    "  if (host->current_buffer) {\n"
    "    assert(host->current_buffer->internal);\n"
    "    wl_surface_attach(host->proxy, host->current_buffer->internal, x, y);\n"
    "  } else {\n"
    "    wl_surface_attach(host->proxy, buffer_proxy, x, y);\n"
    "  }\n",
    "  if (host->current_buffer) {\n"
    "    assert(host->current_buffer->internal);\n"
    "    host->last_attached_host_buffer.Reset();\n"
    "    host->last_attached_buffer = host->current_buffer->internal;\n"
    "    wl_surface_attach(host->proxy, host->current_buffer->internal, x, y);\n"
    "  } else {\n"
    "    host->last_attached_buffer = nullptr;\n"
    "    host->last_attached_host_buffer = host_buffer;\n"
    "    wl_surface_attach(host->proxy, buffer_proxy, x, y);\n"
    "  }\n"
    "  host->detached_before_configure = false;\n",
)

patch_once(
    "compositor/sommelier-compositor.cc",
    "        if (window->xdg_surface) {\n"
    "          wl_surface_commit(host->proxy);\n"
    "          if (host->contents_width && host->contents_height) {\n"
    "            window->realized = 1;\n"
    "          }\n"
    "        }\n",
    "        if (window->xdg_surface) {\n"
    "          if (window->xdg_configured) {\n"
    "            if (host->detached_before_configure) {\n"
    "              struct wl_buffer* last_buf = sl_host_surface_last_buffer(host);\n"
    "              if (last_buf) {\n"
    "                wl_surface_attach(host->proxy, last_buf,\n"
    "                                  host->contents_x_offset,\n"
    "                                  host->contents_y_offset);\n"
    "              }\n"
    "              host->detached_before_configure = false;\n"
    "            }\n"
    "            wl_surface_commit(host->proxy);\n"
    "            if (host->contents_width && host->contents_height) {\n"
    "              window->realized = 1;\n"
    "            }\n"
    "          } else {\n"
    "            window->deferred_commit = true;\n"
    "          }\n"
    "        }\n",
)

patch_once(
    "compositor/sommelier-compositor.cc",
    "  host_surface->proxy_buffer = nullptr;\n",
    "  host_surface->proxy_buffer = nullptr;\n"
    "  host_surface->last_attached_buffer = nullptr;\n"
    "  host_surface->last_attached_host_buffer.Reset();\n"
    "  host_surface->detached_before_configure = false;\n",
)
PY

WL_CFLAGS="$(pkg-config --cflags wayland-client | xargs)"
meson setup "$WORK/build" "$WORK/src/vm_tools/sommelier" \
    --buildtype=release \
    -Dc_args="$WL_CFLAGS" \
    -Dcpp_args="$WL_CFLAGS" \
    -Dxwayland_path=/usr/bin/Xwayland \
    -Dxwayland_gl_driver_path=/usr/lib64/dri \
    -Dwith_tests=false \
    -Dgamepad=true

ninja -C "$WORK/build" sommelier

mkdir -p "$(dirname "$DEST")"
install -m 0755 "$WORK/build/sommelier" "$DEST"
printf 'Installed sommelier (%s) to %s\n' "${SOMMELIER_COMMIT:0:12}" "$DEST"
