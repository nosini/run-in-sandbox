#!/usr/bin/env bash
# Get our private satellite helper without replacing the system package: the
# fork's prebuilt x86_64 release, or with --from-source a build of it here.
# Installs directly into ~/.local/lib/sandbox-game/.
set -euo pipefail
HELPERS="${SANDBOX_HELPERS_DIR:-$HOME/.local/lib/sandbox-game}"
BUILD_DIR="${SATELLITE_BUILD_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/sandbox-game/satellite-build}"
# The reviewed fork commit with the popup lifetime fixes and -app-id, and the release
# built from it. Moving to another one is a change to these lines, never
# whatever the branch or the tag says today.
REPO=https://github.com/nosini/xwayland-satellite
COMMIT=e22d5d28c4f22b2f5edd5f2071a4a5ef85df7d57
TAG=sandbox-0.8.3-2
ASSET=xwayland-satellite-x86_64-linux.tar.gz
SHA256=b26e84322ed60f1f158b295b8dfe15e0100b94f913d591501128234ba7079b3b

FROM_SOURCE=0
case "$*" in
    "") ;;
    --from-source) FROM_SOURCE=1 ;;
    *) echo "usage: get-satellite.sh [--from-source]" >&2; exit 1 ;;
esac
if [ "$FROM_SOURCE" = 0 ] && [ "$(uname -m)" != x86_64 ]; then
    echo "No prebuilt satellite for $(uname -m); building from source." >&2
    FROM_SOURCE=1
fi
if [ "$FROM_SOURCE" = 1 ]; then
    for tool in git cargo pkg-config clang; do
        command -v "$tool" >/dev/null || { echo "Missing build tool: $tool" >&2; exit 1; }
    done
    pkg-config --exists xcb xcb-cursor || {
        echo 'Build needs the XCB and xcb-util-cursor development packages; see docs/satellite.md.' >&2
        exit 1
    }
else
    for tool in curl sha256sum tar; do
        command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
    done
fi
mkdir -p "$BUILD_DIR"
BUILD_DIR="$(cd -- "$BUILD_DIR" && pwd)"
WORK="$(mktemp -d "$BUILD_DIR/work.XXXXXX")"
# -f: Git writes its pack files read-only.
trap 'rm -rf -- "$WORK"; rmdir -- "$BUILD_DIR" 2>/dev/null || true' EXIT

if [ "$FROM_SOURCE" = 1 ]; then
    git -C "$WORK" init --quiet
    git -C "$WORK" fetch --quiet --depth 1 "$REPO.git" "$COMMIT"
    # FETCH_HEAD is the commit the next checkout would take, and checkout can
    # run hooks and smudge filters: verify the hash before it gets that far.
    [ "$(git -C "$WORK" rev-parse FETCH_HEAD)" = "$COMMIT" ] || {
        echo "Fetched source is not commit $COMMIT" >&2; exit 1; }
    git -C "$WORK" -c advice.detachedHead=false -c core.hooksPath=/dev/null \
        checkout --quiet FETCH_HEAD
    export CARGO_TARGET_DIR="$WORK/target"
    cargo build --manifest-path "$WORK/Cargo.toml" --locked --release
    BIN="$CARGO_TARGET_DIR/release/xwayland-satellite"
    LICENSE="$WORK/LICENSE"
else
    curl -fsSL --proto '=https' -o "$WORK/$ASSET" "$REPO/releases/download/$TAG/$ASSET"
    # hashed from stdin: a file name with a newline or backslash makes
    # sha256sum escape its own output, which "hash  filename" checking trips on.
    got="$(sha256sum < "$WORK/$ASSET" | awk '{print $1}')"
    [ "$got" = "$SHA256" ] || {
        echo "Downloaded $ASSET does not match its pinned SHA-256; not installing it" >&2; exit 1; }
    tar -xzf "$WORK/$ASSET" -C "$WORK" --no-same-owner
    [ "$(cat "$WORK/xwayland-satellite/COMMIT")" = "$COMMIT" ] || {
        echo "Release $TAG was not built from commit $COMMIT" >&2; exit 1; }
    BIN="$WORK/xwayland-satellite/xwayland-satellite"
    LICENSE="$WORK/xwayland-satellite/LICENSE"
fi
install -Dm755 "$BIN" "$HELPERS/sandbox-xwayland-satellite"
install -Dm644 "$LICENSE" "$HELPERS/satellite-LICENSE"
printf 'Installed %s\n' "$HELPERS/sandbox-xwayland-satellite"
