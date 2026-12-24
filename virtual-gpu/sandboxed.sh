#!/bin/bash
# sandboxed.sh MODE DISPLAY CMD...: run CMD as a game would run in the
# virtualized GPU mode (MODE venus) or as games run now (MODE direct).
#
# bwrap with the project's seccomp allowlist, then two Landlock domains as
# sandbox-game builds them: the outer one, gamescope's place, may open the
# render nodes; the inner one, the game's, may in direct mode only. In venus
# mode the game reaches the GPU through the Venus socket alone.
# DISPLAY desktop: CMD talks to the desktop's Wayland socket itself.
# DISPLAY gamescope: gamescope runs in the outer domain, nested on the
# desktop, as under sandbox-game, and CMD runs inside it, in the inner one.
# DISPLAY gamescope-noglamor: the same, its Xwayland started without glamor.
# DISPLAY gamescope-dri3: the same, its Xwayland behind xwayland-dri3-filter,
# and CMD without gamescope's Vulkan layer, so that it presents through DRI3.
# Needs VENUS_SOCKET in venus mode.
set -euo pipefail
mode=$1 display=$2; shift 2
case "$mode" in
    direct|venus) ;;
    *) echo "sandboxed.sh: invalid mode '$mode' (use direct or venus)" >&2; exit 1 ;;
esac
case "$display" in
    desktop|gamescope|gamescope-noglamor|gamescope-dri3) ;;
    *) echo "sandboxed.sh: invalid display '$display' (use desktop, gamescope, gamescope-noglamor or gamescope-dri3)" >&2; exit 1 ;;
esac
here="$(cd "$(dirname "$(realpath "$0")")" && pwd)"
checkout="$(dirname "$here")"

case "$WAYLAND_DISPLAY" in
    /*) wl_sock="$WAYLAND_DISPLAY" ;;
    *)  wl_sock="$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY" ;;
esac
nodes=(); for n in /dev/dri/renderD*; do [ -c "$n" ] && nodes+=( "$n" ); done
bw=( --ro-bind /usr /usr --symlink usr/lib64 /lib64 --symlink usr/lib /lib
     --symlink usr/bin /bin --symlink usr/sbin /sbin --ro-bind /etc /etc
     --dev /dev --proc /proc --ro-bind /sys /sys --tmpfs /tmp --dir /tmp/.X11-unix
     --tmpfs /run --perms 0700 --dir /run/user/1
     --ro-bind "$here" /run/check --ro-bind "$checkout/src/security/sandbox-landlock" /run/sandbox-landlock
     --ro-bind "$wl_sock" /run/host-wayland/wayland-0
     --clearenv --setenv PATH /usr/bin --setenv LANG C.UTF-8
     --setenv XDG_RUNTIME_DIR /run/user/1 --setenv HOME /tmp
     --unshare-all --unshare-user --disable-userns --die-with-parent --new-session )
if [ "$mode" != venus ] || [ "$display" != desktop ]; then
    for n in "${nodes[@]}"; do bw+=( --dev-bind "$n" "$n" ); done
fi
common=( --ls / --ro /usr --ro /etc --ro /sys --ro /run/check --ro /run/sandbox-landlock
         --rw /tmp --rw /proc --ls /dev --rw /dev/null --rw /dev/zero --rw /dev/full
         --rw /dev/random --rw /dev/urandom --rw /dev/shm --rw /dev/pts --rw /run/user/1 )
outer=( "${common[@]}" --unix-connect /run/host-wayland/wayland-0 ); inner=( "${common[@]}" )
if [ "$mode" != venus ] || [ "$display" != desktop ]; then
    for n in "${nodes[@]}"; do outer+=( --rw "$n" ); done
fi
# What the game alone is given.
game=( env CHECK_MODE="$mode" CHECK_DISPLAY="$display" )
if [ "$mode" = venus ]; then
    bw+=( --ro-bind "$VENUS_SOCKET" /run/venus.sock )
    outer+=( --unix-connect /run/venus.sock ); inner+=( --unix-connect /run/venus.sock )
    game+=( VK_DRIVER_FILES="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json" VN_DEBUG=vtest
            VTEST_SOCKET_NAME=/run/venus.sock LIBGL_ALWAYS_SOFTWARE=1
            MESA_LOADER_DRIVER_OVERRIDE=zink )
else
    for n in "${nodes[@]}"; do inner+=( --rw "$n" ); done
fi

case "$display" in
    gamescope-noglamor) wrapper=xwayland-no-glamor ;;
    gamescope-dri3)     wrapper=xwayland-dri3-filter
                        bw+=( --perms 0700 --dir /run/sandbox-x11 )
                        outer+=( --rw /run/sandbox-x11 )
                        game+=( DISABLE_GAMESCOPE_WSI=1 ) ;;
    *)                  wrapper="" ;;
esac
if [ -n "$wrapper" ]; then
    bw+=( --ro-bind "$(command -v Xwayland)" /run/xwayland-real
          --ro-bind "$here/$wrapper" /usr/bin/Xwayland )
    outer+=( --ro /run/xwayland-real )
fi
if [ "$display" != desktop ]; then
    # Nested gamescope will not start without the card nodes in sight; it
    # never opens them, and no Landlock rule lets anything else do so.
    for n in /dev/dri/card*; do [ -c "$n" ] && bw+=( --dev-bind "$n" "$n" ); done
    run=( env WAYLAND_DISPLAY=/run/host-wayland/wayland-0 gamescope -W 1280 -H 720 -- )
    inner+=( --unix-connect-where-writable --no-abstract-scope )
else
    run=()
    game+=( WAYLAND_DISPLAY=/run/host-wayland/wayland-0 )
    inner+=( --unix-connect /run/host-wayland/wayland-0 )
fi

exec 9< <(SANDBOX_SECCOMP_POLICY=allowlist python3 -I "$checkout/src/security/sandbox-seccomp")
exec bwrap "${bw[@]}" --seccomp 9 -- \
    /run/sandbox-landlock "${outer[@]}" -- ${run[@]+"${run[@]}"} \
    /run/sandbox-landlock "${inner[@]}" -- "${game[@]}" "$@"
