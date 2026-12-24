#!/usr/bin/env bash
# microvm/test-vm-poc.sh — Live KVM integration & adversarial isolation tests for --microvm PoC.
#
# Runs against a built microvm/ directory on a KVM-capable host or build VM.
# Pass --allow-lavapipe on a GPU-less VM; omit on a host with a physical GPU
# (optionally pass --render-node /dev/dri/renderD128).
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$DIR/.." && pwd)"
SUP="$DIR/sandbox-vm-supervisor"
UID_HELPER="$ROOT/src/security/sandbox-uid"

GPU_ARGS=()
SOMMELIER=""
while [ $# -gt 0 ]; do
    case "$1" in
        --allow-lavapipe) GPU_ARGS+=( --allow-lavapipe ); shift ;;
        --render-node)    GPU_ARGS+=( --render-node "$2" ); shift 2 ;;
        --sommelier)      SOMMELIER="$2"; shift 2 ;;
        *) echo "usage: $0 [--allow-lavapipe] [--render-node /dev/dri/renderD128] [--sommelier PATH]" >&2; exit 2 ;;
    esac
done

TMP="$(mktemp -d -t microvm-poc-test-XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

echo "=== 1. Confined boot, positive Venus GPU handshake, /dev/ntsync, unprivileged uid, exit code ==="
out="$("$SUP" "${GPU_ARGS[@]}" -- /bin/sh -c '
    set -eu
    id
    test "$(id -u)" = "1000"
    test -c /dev/ntsync
    exec 3<>/dev/ntsync
    exec 3>&-
    test -c /dev/dri/renderD128
    # Verify guest cannot see host /home or /root contents
    test ! -e /root/.ssh
    # Verify loopback works while external network is unreachable
    python3 -I -c "
import errno, socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.connect((\"1.1.1.1\", 80))
    raise SystemExit(\"unexpected external connect\")
except OSError as e:
    assert e.errno == errno.ENETUNREACH, f\"expected ENETUNREACH, got {e}\"
finally:
    s.close()
sv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
sv.settimeout(2.0)
try:
    sv.connect((2, 22))
    raise SystemExit(\"unexpected host vsock connect\")
except OSError:
    pass
finally:
    sv.close()
print(\"NET_AND_VSOCK_ISOLATED\")
"
    exit 42
')" && rc=0 || rc=$?
printf '%s\n' "$out"
[ "$rc" -eq 42 ] || fail "expected exit code 42, got $rc"
[[ "$out" == *"NET_AND_VSOCK_ISOLATED"* ]] || fail "missing NET_AND_VSOCK_ISOLATED"
pass "confined boot + Venus handshake + /dev/ntsync + unprivileged uid + offline/TSI + exit code 42"

echo "=== 2. VirGL / VirGL2 / DRM native context refusal ==="
out="$("$SUP" "${GPU_ARGS[@]}" -- /helpers/sandbox-vm-gpu-probe --check-context-refusal)"
printf '%s\n' "$out"
[[ "$out" == *"CAPSET VIRGL id=1 rc=0 nonzero=0"* ]] || fail "VIRGL caps not empty"
[[ "$out" == *"CAPSET VIRGL2 id=2 rc=0 nonzero=0"* ]] || fail "VIRGL2 caps not empty"
[[ "$out" == *"CAPSET DRM id=6 rc=0 nonzero=0"* ]] || fail "DRM caps not empty"
[[ "$out" == *"CAPSET VENUS id=4 rc=0 nonzero=1"* ]] || fail "VENUS caps missing"
pass "VirGL/VirGL2/DRM caps empty and host-rejected while Venus works"

echo "=== 3. Guest-root read-only virtiofs enforcement ==="
"$SUP" "${GPU_ARGS[@]}" --uid 0 --gid 0 -- /bin/sh -c '
    set -eu
    test "$(id -u)" = "0"
    if touch /usr/.escape_test 2>/dev/null; then exit 1; fi
    if touch /helpers/.escape_test 2>/dev/null; then exit 1; fi
    mount -o remount,rw /usr 2>/dev/null || true
    if touch /usr/.escape_test2 2>/dev/null; then exit 1; fi
    echo "RO_ENFORCED_AGAINST_GUEST_ROOT"
'
pass "host-enforced read-only virtiofs blocks writes even from guest UID 0"

echo "=== 4. Bidirectional capture compatibility (bwrap kernel OverlayFS <-> microVM fuse-overlayfs) ==="
LOWER="$TMP/game-lower"
CAP="$TMP/cap"
mkdir -p "$LOWER/sub" "$CAP/overlay/rw" "$CAP/overlay/work" "$CAP/home" "$CAP/merged"
printf 'lower-orig\n' > "$LOWER/orig.txt"
printf 'lower-old-a\n' > "$LOWER/sub/old_a.txt"
printf 'lower-old-b\n' > "$LOWER/sub/old_b.txt"
printf '#!/bin/sh\necho ok\n' > "$LOWER/run.sh"
chmod 0755 "$LOWER/run.sh"

# 4a. Start capture with bwrap kernel OverlayFS
bwrap --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --proc /proc --dev /dev --tmpfs /tmp \
    --overlay-src "$LOWER" --overlay "$CAP/overlay/rw" "$CAP/overlay/work" /game \
    -- /bin/sh -c 'set -eu; echo from-bwrap > /game/bwrap.txt; test "$(cat /game/sub/old_a.txt)" = "lower-old-a"'
pass "4a: created capture with bwrap kernel OverlayFS"

# 4b. Open capture in microVM (fuse-overlayfs + virtiofs): modify, delete file, replace dir, symlink, exec
"$SUP" "${GPU_ARGS[@]}" --game-dir "$LOWER" --capture-dir "$CAP" -- /bin/sh -c '
    set -eu
    test "$(cat /game/bwrap.txt)" = "from-bwrap"
    echo from-vm > /game/orig.txt
    rm /game/bwrap.txt
    rm -rf /game/sub
    mkdir /game/sub
    echo new-in-sub > /game/sub/fresh.txt
    ln -s sub/fresh.txt /game/link_fresh
    printf "#!/bin/sh\necho vm-exec\n" > /game/vm_exec.sh
    chmod 0755 /game/vm_exec.sh
'
test -e "$CAP/.overlay-fuse" || fail "missing sticky $CAP/.overlay-fuse marker after microVM"
pass "4b: modified capture in microVM (deleted file, replaced dir, symlink, exec)"

# 4c. Convert under host helper and reopen in bwrap kernel OverlayFS
"$UID_HELPER" adopt-overlay "$CAP"
test ! -e "$CAP/.overlay-fuse" || fail "sticky $CAP/.overlay-fuse marker was not cleared after adopt-overlay"

bwrap --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --proc /proc --dev /dev --tmpfs /tmp \
    --overlay-src "$LOWER" --overlay "$CAP/overlay/rw" "$CAP/overlay/work" /game \
    -- /bin/sh -c '
    set -eu
    test "$(cat /game/orig.txt)" = "from-vm"
    test ! -e /game/bwrap.txt
    test ! -e /game/sub/old_a.txt
    test ! -e /game/sub/old_b.txt
    test ! -e /game/sub/.wh..wh..opq
    test "$(cat /game/sub/fresh.txt)" = "new-in-sub"
    test "$(readlink /game/link_fresh)" = "sub/fresh.txt"
    test -x /game/vm_exec.sh
    test -x /game/run.sh
    echo back-from-bwrap > /game/sub/bwrap2.txt
'
pass "4c: reopened in bwrap kernel OverlayFS with zero resurrected files and no .wh..wh..opq leak"

# 4d. Reopen in microVM (fuse-overlayfs) again to confirm round-trip back to FUSE
"$SUP" "${GPU_ARGS[@]}" --game-dir "$LOWER" --capture-dir "$CAP" -- /bin/sh -c '
    set -eu
    test "$(cat /game/orig.txt)" = "from-vm"
    test ! -e /game/bwrap.txt
    test ! -e /game/sub/old_a.txt
    test ! -e /game/sub/old_b.txt
    test "$(cat /game/sub/fresh.txt)" = "new-in-sub"
    test "$(cat /game/sub/bwrap2.txt)" = "back-from-bwrap"
    test -x /game/vm_exec.sh
'
test "$(cat "$LOWER/orig.txt")" = "lower-orig" || fail "lower dir was mutated!"
test "$(cat "$LOWER/sub/old_a.txt")" = "lower-old-a" || fail "lower dir sub/old_a.txt was mutated!"
pass "4d: round-tripped back to microVM cleanly with lower dir untouched"

# 4e. ':' in host and guest paths: the game folder shared twice, as KiriKiri's
# is, a writable folder, and files outside and inside a writable share.
CGAME="$TMP/Title: Sub"
CRW="$TMP/rw: dir"
mkdir -p "$CGAME" "$CRW"
printf 'colon-game\n' > "$CGAME/a: b.txt"
printf 'colon-file\n' > "$TMP/f: 1.ini"
"$SUP" "${GPU_ARGS[@]}" --game-dir "$CGAME" --capture-dir "$TMP/cap: 2" \
    --share-ro ro1 "$CGAME" /kirikiri-install \
    --share-ro ro2 "$CGAME" "/game/ro: nested" \
    --share-rw rw1 "$CRW" "/opt/rw: dir" \
    --bind-file-ro "$TMP/f: 1.ini" "/opt/f: 1.ini" \
    --bind-file-ro "$TMP/f: 1.ini" "/game/f: 1.ini" \
    -- /bin/sh -c '
    set -eu
    for f in "/game/a: b.txt" "/kirikiri-install/a: b.txt" "/game/ro: nested/a: b.txt"; do
        test "$(cat "$f")" = "colon-game"
    done
    test "$(cat "/opt/f: 1.ini")" = "colon-file"
    test "$(cat "/game/f: 1.ini")" = "colon-file"
    for f in "/kirikiri-install/x" "/game/ro: nested/x" "/game/f: 1.ini"; do
        if (echo x > "$f") 2>/dev/null; then echo "writable: $f" >&2; exit 1; fi
    done
    echo from-vm > "/opt/rw: dir/out: 1.txt"
'
test "$(cat "$CRW/out: 1.txt")" = "from-vm" || fail "write through a share with ':' in its path was lost"
test "$(ls "$CGAME")" = "a: b.txt" || fail "game folder with ':' in its path was changed"
pass "4e: ':' in host and guest paths of shares and single files"

if [ -n "$SOMMELIER" ] && command -v weston >/dev/null; then
    echo "=== 5. Sommelier Wayland + Xwayland forwarding over CROSS_DOMAIN ==="
    WTMP="$TMP/weston"
    mkdir -m 0700 "$WTMP"
    XDG_RUNTIME_DIR="$WTMP" weston --backend=headless --socket=wayland-vm-test --width=1280 --height=720 >"$WTMP/weston.log" 2>&1 &
    WPID=$!
    trap 'kill "$WPID" 2>/dev/null || true; rm -rf "$TMP"' EXIT
    for _ in $(seq 1 50); do [ -S "$WTMP/wayland-vm-test" ] && break; sleep 0.1; done
    [ -S "$WTMP/wayland-vm-test" ] || { cat "$WTMP/weston.log" >&2; fail "weston did not create socket"; }

    out="$("$SUP" "${GPU_ARGS[@]}" \
        --wayland-socket "$WTMP/wayland-vm-test" \
        --sommelier "$SOMMELIER" \
        --xwayland \
        -- /bin/sh -c '
            set -eu
            test -n "$WAYLAND_DISPLAY"
            test -S "$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY"
            test "$DISPLAY" = ":0"
            test -S /tmp/.X11-unix/X0
            # Verify RLIMIT_NOFILE was raised well above default 1024
            nof=$(ulimit -n)
            test "$nof" -ge 65536
            python3 -I -c "
import socket, struct
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(\"/tmp/.X11-unix/X0\")
s.sendall(struct.pack(\"<BBHHHHH\", ord(\"l\"), 0, 11, 0, 0, 0, 0))
hdr = s.recv(8)
assert len(hdr) == 8 and hdr[0] == 1, f\"X11 setup failed: {hdr!r}\"
s.close()
print(\"X11_SETUP_OK\")
"
            # wl_output.release must not cost the client its connection: libdecor
            # sends it when a compositor (gamescope) lacks wl_subcompositor.
            python3 -I -c "
import os, socket, struct
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(10)
s.connect(os.path.join(os.environ[\"XDG_RUNTIME_DIR\"], os.environ[\"WAYLAND_DISPLAY\"]))
buf = b\"\"
def request(obj, op, body):
    s.sendall(struct.pack(\"=II\", obj, (8 + len(body)) << 16 | op) + body)
def sync(callback):
    global buf
    request(1, 0, struct.pack(\"=I\", callback))
    events = []
    while True:
        while len(buf) >= 8 and len(buf) >= struct.unpack_from(\"=I\", buf, 4)[0] >> 16:
            obj, head = struct.unpack_from(\"=II\", buf)
            body, buf = buf[8:head >> 16], buf[head >> 16:]
            assert (obj, head & 0xffff) != (1, 0), f\"protocol error: {body!r}\"
            if obj == callback:
                return events
            events.append((obj, head & 0xffff, body))
        data = s.recv(65536)
        assert data, \"disconnected\"
        buf += data
request(1, 1, struct.pack(\"=I\", 2))
name = next(struct.unpack_from(\"=I\", body)[0] for obj, op, body in sync(3)
            if (obj, op) == (2, 0) and body[8:18] == b\"wl_output\\0\")
request(2, 0, struct.pack(\"=II12sII\", name, 10, b\"wl_output\", 3, 4))
sync(5)
request(4, 0, b\"\")
sync(6)
print(\"OUTPUT_RELEASE_OK\")
"
            echo "WAYLAND_AND_XWAYLAND_OK nofile=$nof"
            exit 7
        ')" && rc=0 || rc=$?
    printf '%s\n' "$out"
    [ "$rc" -eq 7 ] || fail "expected exit code 7 from Sommelier session, got $rc"
    [[ "$out" == *"X11_SETUP_OK"* ]] || fail "X11 setup did not succeed"
    [[ "$out" == *"OUTPUT_RELEASE_OK"* ]] || fail "wl_output.release disconnected the client"
    [[ "$out" == *"WAYLAND_AND_XWAYLAND_OK"* ]] || fail "Wayland+Xwayland check failed"
    kill "$WPID" 2>/dev/null || true
    pass "Sommelier Wayland + Xwayland forwarding + wl_output.release + RLIMIT_NOFILE + exit code propagation"
fi

echo "ALL MICROVM POC TESTS PASSED!"
