#!/usr/bin/env bash
# microvm/desktop-poc.sh — Launch a microVM Venus session inside a host gamescope window.
#
# Examples:
#   # Quick 3D Vulkan cube over virtio-gpu Venus + Sommelier + gamescope:
#   ./microvm/desktop-poc.sh -- /usr/bin/vkcube-wayland
#
#   # Real Proton DX11/DX12 game benchmark with MangoHud frame-time overlay:
#   ./microvm/desktop-poc.sh --mangoapp --xwayland \
#       --proton-dir ~/.local/share/Steam/compatibilitytools.d/GE-Proton... \
#       --game-dir /path/to/game --capture-dir /tmp/bench-cap \
#       -- /proton/proton run /game/Game.exe
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
SUP="$DIR/sandbox-vm-supervisor"

WIDTH=1920
HEIGHT=1080
RENDER_NODE="/dev/dri/renderD128"
GPU_SHM_MIB=8192
SOMMELIER=""
MANGOAPP=0
FULLSCREEN=0
FORCE_GRAB_CURSOR=0
EXTRA_SUP=()

# Sensible defaults matching the plan: 50% physical RAM, logical CPUs - 2.
NCPU="$(nproc)"
VCPUS=$(( NCPU > 2 ? NCPU - 2 : 1 ))
MEM_KB="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
RAM_MIB=$(( MEM_KB / 1024 / 2 ))
[ "$RAM_MIB" -ge 1024 ] || RAM_MIB=1024

while [ $# -gt 0 ]; do
    case "$1" in
        --width)       WIDTH="$2"; shift 2 ;;
        --height)      HEIGHT="$2"; shift 2 ;;
        --vcpus)       VCPUS="$2"; shift 2 ;;
        --ram-mib)     RAM_MIB="$2"; shift 2 ;;
        --gpu-shm-mib) GPU_SHM_MIB="$2"; shift 2 ;;
        --render-node) RENDER_NODE="$2"; shift 2 ;;
        --sommelier)   SOMMELIER="$2"; shift 2 ;;
        --mangoapp)    MANGOAPP=1; shift ;;
        -f|--fullscreen) FULLSCREEN=1; shift ;;
        --force-grab-cursor) FORCE_GRAB_CURSOR=1; shift ;;
        --xwayland|--glamor) EXTRA_SUP+=( "$1" ); shift ;;
        --game-dir|--capture-dir|--home-dir|--proton-dir|--prefix-dir|--prefix-lower|--workdir|--env|--log-level)
            EXTRA_SUP+=( "$1" "$2" ); shift 2 ;;
        --share-ro|--share-rw)
            EXTRA_SUP+=( "$1" "$2" "$3" "$4" ); shift 4 ;;
        --)            shift; break ;;
        -h|--help)
            sed -n '2,12p' "$0"
            exit 0 ;;
        *)
            echo "desktop-poc.sh: unknown option: $1 (pass -- before guest command)" >&2
            exit 2 ;;
    esac
done

[ $# -gt 0 ] || { echo "desktop-poc.sh: missing guest command after --" >&2; exit 2; }
command -v gamescope >/dev/null || { echo "desktop-poc.sh: gamescope not installed" >&2; exit 1; }

[ -z "$SOMMELIER" ] || EXTRA_SUP+=( --sommelier "$SOMMELIER" )

GS_ARGS=(
    gamescope
    -W "$WIDTH" -H "$HEIGHT" -w "$WIDTH" -h "$HEIGHT"
    --expose-wayland
)
[ "$MANGOAPP" = 1 ] && GS_ARGS+=( --mangoapp )
[ "$FULLSCREEN" = 1 ] && GS_ARGS+=( -f )
[ "$FORCE_GRAB_CURSOR" = 1 ] && GS_ARGS+=( --force-grab-cursor )

# gamescope creates its private Wayland socket ($XDG_RUNTIME_DIR/$WAYLAND_DISPLAY)
# and passes it to this inner launcher, which forwards ONLY that one socket into
# sandbox-vm-supervisor's confined VMM domain.
exec "${GS_ARGS[@]}" -- /bin/sh -c '
    set -eu
    sup="$1"; shift
    if [ -z "${WAYLAND_DISPLAY:-}" ] || [ -z "${XDG_RUNTIME_DIR:-}" ]; then
        echo "desktop-poc.sh: gamescope did not set WAYLAND_DISPLAY / XDG_RUNTIME_DIR" >&2
        exit 1
    fi
    sock="$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY"
    i=0
    while [ ! -S "$sock" ] && [ "$i" -lt 100 ]; do
        i=$((i + 1))
        sleep 0.05
    done
    [ -S "$sock" ] || { echo "desktop-poc.sh: gamescope socket missing: $sock" >&2; exit 1; }
    rc=0
    "$sup" --wayland-socket "$sock" "$@" || rc=$?
    echo "desktop-poc: guest exited with status $rc" >&2
    exit "$rc"
' _ "$SUP" \
    --vcpus "$VCPUS" \
    --ram-mib "$RAM_MIB" \
    --gpu-shm-mib "$GPU_SHM_MIB" \
    --render-node "$RENDER_NODE" \
    "${EXTRA_SUP[@]}" \
    -- "$@"
