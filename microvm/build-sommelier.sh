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
python3 -c 'import jinja2' 2>/dev/null || {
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

# libkrun 1.19.7 advertises VIRTIO_GPU_F_BLOB_ALIGNMENT (page size) and Linux
# 7.x virtio-gpu enforces IS_ALIGNED(size, blob_alignment) in verify_blob().
# Host Wayland compositors (e.g. gamescope/wlroots) send non-page-aligned shmem
# fds like zwp_linux_dmabuf_feedback_v1 format_table and XKB keymaps; round
# drm_rc_blob.size up to PAGE_SIZE so RESOURCE_CREATE_BLOB does not return EINVAL.
python3 - "$WORK/src/vm_tools/sommelier/virtualization/virtgpu_channel.cc" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
src = p.read_text()
old = "  drm_rc_blob.size = size;\n"
new = "  drm_rc_blob.size = size ? ((size + PAGE_SIZE - 1) & ~(uint64_t)(PAGE_SIZE - 1)) : PAGE_SIZE;\n"
assert src.count(old) == 1, f"unexpected virtgpu_channel.cc create_host_blob layout ({src.count(old)})"
p.write_text(src.replace(old, new, 1))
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
