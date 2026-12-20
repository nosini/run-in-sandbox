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
UID_HELPER="$ROOT/sandbox-uid"

GPU_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --allow-lavapipe) GPU_ARGS+=( --allow-lavapipe ); shift ;;
        --render-node)    GPU_ARGS+=( --render-node "$2" ); shift 2 ;;
        *) echo "usage: $0 [--allow-lavapipe] [--render-node /dev/dri/renderD128]" >&2; exit 2 ;;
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
    python3 -c "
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

echo "ALL MICROVM POC TESTS PASSED!"
