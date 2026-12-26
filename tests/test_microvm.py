#!/usr/bin/env python3
"""Unit tests for microvm/ initramfs caching, control bridge, and helpers."""
import array
from concurrent.futures import ThreadPoolExecutor
import errno
import gzip
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
INITRAMFS_BIN = ROOT / "microvm" / "sandbox-vm-initramfs"
SUPERVISOR_BIN = ROOT / "microvm" / "sandbox-vm-supervisor"
AGENT_BIN = ROOT / "microvm" / "sandbox-vm-guest-agent"
SANDBOX_GAME = repo_path("sandbox-game")
SANDBOX_ATTACH = repo_path("sandbox-attach")
SANDBOX_LIB = repo_path("sandbox-game-lib")


def load_script(name, path):
    loader = SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    sys.dont_write_bytecode, saved = True, sys.dont_write_bytecode
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved
    return mod


SUPERVISOR = load_script("sandbox_vm_supervisor", SUPERVISOR_BIN)


def parse_cpio_newc(blob):
    """Return {name: data} from a SVR4 newc cpio archive."""
    out = {}
    off = 0
    while off < len(blob):
        assert blob[off:off + 6] == b"070701", f"bad cpio magic at {off}"
        filesize = int(blob[off + 54:off + 62], 16)
        namesize = int(blob[off + 94:off + 102], 16)
        off += 110
        name = blob[off:off + namesize - 1].decode("utf-8")
        off += namesize
        off = (off + 3) & ~3
        data = blob[off:off + filesize]
        off += filesize
        off = (off + 3) & ~3
        if name == "TRAILER!!!":
            break
        out[name] = data
    return out


class InitramfsBuilderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.init_bin = self.base / "sandbox-vm-init"
        self.init_bin.write_bytes(b"\x7fELFfake-init-v1")
        self.mods_root = self.base / "modules"
        self.cache_dir = self.base / "cache"
        self._make_fake_kernel("7.3.8-test")

    def _make_fake_kernel(self, kver):
        kdir = self.mods_root / kver
        (kdir / "kernel").mkdir(parents=True, exist_ok=True)
        files = {
            "kernel/virtio_mmio.ko": b"MMIO_DATA",
            "kernel/fuse.ko": b"FUSE_DATA",
            "kernel/virtiofs.ko": b"VFS_DATA",
            "kernel/virtio_dma_buf.ko": b"DMABUF_DATA",
            "kernel/virtio-gpu.ko": b"GPU_DATA",
            "kernel/ntsync.ko": b"NTSYNC_DATA",
            "kernel/vsock.ko": b"VSOCK_DATA",
            "kernel/vmw_vsock_virtio_transport.ko": b"VTRANS_DATA",
            "kernel/failover.ko": b"FAILOVER_DATA",
            "kernel/virtio_net.ko": b"VNET_DATA",
        }
        for rel, content in files.items():
            (kdir / rel).write_bytes(content)
        (kdir / "modules.dep").write_text(
            "kernel/virtio_mmio.ko:\n"
            "kernel/fuse.ko:\n"
            "kernel/virtiofs.ko: kernel/fuse.ko\n"
            "kernel/virtio_dma_buf.ko:\n"
            "kernel/virtio-gpu.ko: kernel/virtio_dma_buf.ko\n"
            "kernel/ntsync.ko:\n"
            "kernel/vsock.ko:\n"
            "kernel/vmw_vsock_virtio_transport.ko: kernel/vsock.ko\n"
            "kernel/failover.ko:\n"
            "kernel/virtio_net.ko: kernel/failover.ko\n"
        )
        return kdir

    def _run_builder(self, kver="7.3.8-test", extra=()):
        res = subprocess.run(
            [str(INITRAMFS_BIN),
             "--init", str(self.init_bin),
             "--kver", kver,
             "--modules-root", str(self.mods_root),
             "--cache-dir", str(self.cache_dir),
             *extra],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return res.stdout.decode().strip()

    def test_builds_valid_cpio_with_ordered_core_and_net_modules(self):
        out_path = Path(self._run_builder())
        self.assertTrue(out_path.is_file())
        entries = parse_cpio_newc(gzip.decompress(out_path.read_bytes()))
        self.assertEqual(entries["init"], b"\x7fELFfake-init-v1")
        order = entries["mods/order"].decode().splitlines()
        self.assertEqual(order[0], "/mods/00_virtio_mmio.ko")
        # Dependency must precede dependent (fuse before virtiofs, failover before virtio_net).
        names = [Path(x).name.split("_", 1)[1] for x in order]
        self.assertLess(names.index("fuse.ko"), names.index("virtiofs.ko"))
        self.assertLess(names.index("virtio_dma_buf.ko"), names.index("virtio-gpu.ko"))
        self.assertLess(names.index("vsock.ko"), names.index("vmw_vsock_virtio_transport.ko"))
        self.assertLess(names.index("failover.ko"), names.index("virtio_net.ko"))
        for line in order:
            self.assertIn(line.lstrip("/"), entries)

    def test_cache_key_changes_when_init_module_or_kver_changes(self):
        k1 = self._run_builder(extra=("--print-key",))
        self.init_bin.write_bytes(b"\x7fELFfake-init-v2")
        k2 = self._run_builder(extra=("--print-key",))
        self.assertNotEqual(k1, k2)

        (self.mods_root / "7.3.8-test/kernel/ntsync.ko").write_bytes(b"NTSYNC_V2")
        k3 = self._run_builder(extra=("--print-key",))
        self.assertNotEqual(k2, k3)

        self._make_fake_kernel("7.3.9-test")
        k4 = self._run_builder(kver="7.3.9-test", extra=("--print-key",))
        self.assertNotEqual(k3, k4)

    def test_concurrent_builds_atomically_produce_identical_cache_file(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(lambda _: self._run_builder(), range(4)))
        self.assertEqual(len(set(paths)), 1)
        out = Path(paths[0])
        self.assertTrue(out.is_file())
        # No leftover .tmp files in cache dir.
        self.assertEqual([p.name for p in self.cache_dir.iterdir()], [out.name])
        entries = parse_cpio_newc(gzip.decompress(out.read_bytes()))
        self.assertIn("init", entries)

    def test_missing_required_module_fails_closed(self):
        kdir = self._make_fake_kernel("7.3.8-broken")
        (kdir / "modules.dep").write_text("kernel/fuse.ko:\n")
        res = subprocess.run(
            [str(INITRAMFS_BIN),
             "--init", str(self.init_bin),
             "--kver", "7.3.8-broken",
             "--modules-root", str(self.mods_root),
             "--cache-dir", str(self.cache_dir)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(b"missing required module", res.stderr)


class ControlSeqpacketBridgeTests(unittest.TestCase):
    def test_forwards_seqpacket_messages_and_scm_rights_and_counts_activity(self):
        vmm_bridge, vmm_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        rs_bridge, rs_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(vmm_end.close)
        self.addCleanup(rs_end.close)
        bridge = SUPERVISOR.ControlSeqpacketBridge(vmm_bridge, rs_bridge)
        self.addCleanup(bridge.stop)

        r_fd, w_fd = os.pipe()
        self.addCleanup(os.close, r_fd)
        self.addCleanup(os.close, w_fd)
        os.write(w_fd, b"venus-ctx")

        vmm_end.sendmsg([b"CREATE_CTX"],
                        [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [r_fd]))])
        data, anc, _, _ = rs_end.recvmsg(1024, socket.CMSG_SPACE(4 * 4))
        self.assertEqual(data, b"CREATE_CTX")
        got_fds = array.array("i")
        for level, ctype, raw in anc:
            if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
                got_fds.frombytes(raw[:len(raw) - len(raw) % got_fds.itemsize])
        self.assertEqual(len(got_fds), 1)
        try:
            self.assertEqual(os.read(got_fds[0], 32), b"venus-ctx")
        finally:
            os.close(got_fds[0])

        rs_end.send(b"CTX_OK")
        self.assertEqual(vmm_end.recv(1024), b"CTX_OK")

        # A message is counted just after it is passed on.
        deadline = time.monotonic() + 5
        while bridge.stats()[1] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        v2r, r2v, fds_fwd, closed = bridge.stats()
        self.assertEqual((v2r, r2v, fds_fwd, closed), (1, 1, 1, False))

    def test_msg_trunc_fails_closed(self):
        from unittest import mock
        vmm_bridge, vmm_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        rs_bridge, rs_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(vmm_end.close)
        self.addCleanup(rs_end.close)
        bridge = SUPERVISOR.ControlSeqpacketBridge(vmm_bridge, rs_bridge)
        self.addCleanup(bridge.stop)

        fake_src = mock.Mock()
        fake_src.recvmsg.return_value = (b"x" * 65536, [], socket.MSG_TRUNC, None)
        fake_dst = mock.Mock()
        self.assertFalse(bridge._forward_one(fake_src, fake_dst, "vmm"))
        fake_dst.sendmsg.assert_not_called()


class ConfinementCommandTests(unittest.TestCase):
    def test_start_confined_vmm_isolates_namespaces_seccomp_and_non_tmp_paths(self):
        from unittest import mock
        with tempfile.TemporaryDirectory(prefix="sandbox-vm-run-") as td:
            run_tmp = Path(td)
            stage_root = run_tmp / "root"
            rw_root = run_tmp / "rw"
            vmm_xdg = run_tmp / "vmm-xdg"
            ctrl_sock = run_tmp / "ctrl.sock"
            attach_dir = run_tmp / "attach"
            attach_sock = attach_dir / "s"
            seccomp_bpf = run_tmp / "vmm-seccomp.bpf"
            seccomp_bpf.write_bytes(b"BPF")
            for d in (stage_root, rw_root, vmm_xdg, attach_dir):
                d.mkdir(parents=True, exist_ok=True)
            ctrl_sock.touch()

            rs_a, rs_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self.addCleanup(rs_a.close)
            self.addCleanup(rs_b.close)

            captured = {}
            def fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env")
                captured["pass_fds"] = kwargs.get("pass_fds")
                return mock.Mock()

            with mock.patch.object(SUPERVISOR.os.path, "exists", return_value=True), \
                 mock.patch.object(SUPERVISOR.os.path, "isdir", return_value=True), \
                 mock.patch.object(SUPERVISOR.os.path, "islink", return_value=False), \
                 mock.patch.object(SUPERVISOR.subprocess, "Popen", side_effect=fake_popen):
                SUPERVISOR.start_confined_vmm(
                    ROOT, run_tmp / "sandbox-vm", run_tmp / "vmlinuz", run_tmp / "initramfs.cpio.gz",
                    stage_root, [("/usr", str(stage_root / "usr")), ("/opt/mod", str(stage_root / ".ro-mounts/00_mod"))],
                    rw_root, [("/tmp/fake-game", str(rw_root / "00_game"))],
                    ctrl_sock, "/run/user/1000/wayland-0", vmm_xdg,
                    4, 4096, 2048, rs_b.fileno(), 1,
                    pulse_sock="/run/user/1000/sandbox-pulse/native",
                    discord_sock="/run/user/1000/discord.sock",
                    attach_dir=attach_dir, attach_sock=attach_sock,
                    seccomp_bpf=seccomp_bpf,
                )

            cmd = captured["cmd"]
            # Split bwrap, landlock, and vmm argv by "--".
            sep1 = cmd.index("--")
            sep2 = cmd.index("--", sep1 + 1)
            bwrap_part = cmd[:sep1]
            ll_part = cmd[sep1 + 1:sep2]
            vmm_part = cmd[sep2 + 1:]

            for flag in ("--unshare-all", "--unshare-user", "--disable-userns",
                         "--die-with-parent", "--new-session", "--seccomp"):
                self.assertIn(flag, bwrap_part)
            self.assertNotIn("/dev/dri", bwrap_part)
            # What tells the installed versions is hidden from the VMM and
            # from the guest, whose /usr is the second one.
            line = " ".join(bwrap_part)
            for usr in ("/usr", "/run/vm/root/usr"):
                bound = line.index(f"--ro-bind /usr {usr} ")
                for folder in ("lib/sysimage", "lib/modules", "src"):
                    self.assertGreater(
                        line.find(f"--tmpfs {usr}/{folder} --remount-ro {usr}/{folder}"), bound,
                        f"{usr}/{folder}")

            # No Landlock --ro or --unix-connect path may sit under /tmp (where --rw /tmp would override it).
            for i in range(len(ll_part) - 1):
                if ll_part[i] in ("--ro", "--unix-connect"):
                    self.assertFalse(
                        ll_part[i + 1].startswith("/tmp/") or ll_part[i + 1] == "/tmp",
                        f"Landlock {ll_part[i]} {ll_part[i+1]} would be overridden by --rw /tmp",
                    )

            self.assertIn("/run/vm/root", ll_part)
            self.assertIn("/run/vm/rw", ll_part)
            self.assertIn("/run/vm/xdg", ll_part)
            self.assertIn("/run/vm/ctrl.sock", ll_part)
            self.assertIn("/run/vm/root/.ro-mounts/00_mod", ll_part)
            self.assertEqual(vmm_part[0], "/run/vm/sandbox-vm")
            self.assertEqual(vmm_part[vmm_part.index("--root") + 1], "/run/vm/root")
            self.assertEqual(vmm_part[vmm_part.index("--share-rw") + 1], "rw:/run/vm/rw")
            self.assertEqual(captured["env"], {
                "PATH": "/usr/bin:/bin",
                "HOME": "/tmp",
                "XDG_RUNTIME_DIR": "/run/vm/xdg",
                "WAYLAND_DISPLAY": "wayland-0",
            })

    def test_start_confined_vmm_wraps_with_sandbox_display_when_wayland_app_id_set(self):
        from unittest import mock
        with tempfile.TemporaryDirectory(prefix="sandbox-vm-run-") as td:
            run_tmp = Path(td)
            stage_root = run_tmp / "root"
            rw_root = run_tmp / "rw"
            vmm_xdg = run_tmp / "vmm-xdg"
            ctrl_sock = run_tmp / "ctrl.sock"
            seccomp_bpf = run_tmp / "vmm-seccomp.bpf"
            seccomp_bpf.write_bytes(b"BPF")
            for d in (stage_root, rw_root, vmm_xdg):
                d.mkdir(parents=True, exist_ok=True)
            ctrl_sock.touch()

            rs_a, rs_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self.addCleanup(rs_a.close)
            self.addCleanup(rs_b.close)

            captured = {}
            def fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env")
                return mock.Mock()

            with mock.patch.object(SUPERVISOR.os.path, "exists", return_value=True), \
                 mock.patch.object(SUPERVISOR.subprocess, "Popen", side_effect=fake_popen):
                SUPERVISOR.start_confined_vmm(
                    ROOT, run_tmp / "sandbox-vm", run_tmp / "vmlinuz", run_tmp / "initramfs.cpio.gz",
                    stage_root, [("/usr", str(stage_root / "usr"))],
                    rw_root, [], ctrl_sock, "/run/user/1000/wayland-0", vmm_xdg,
                    4, 4096, 2048, rs_b.fileno(), 1,
                    seccomp_bpf=seccomp_bpf, wayland_app_id="sandbox-game-Demo",
                )

            cmd = captured["cmd"]
            sep1 = cmd.index("--")
            sep2 = cmd.index("--", sep1 + 1)
            bwrap_part = cmd[:sep1]
            ll_part = cmd[sep1 + 1:sep2]
            vmm_part = cmd[sep2 + 1:]

            self.assertIn("/sandbox-display", bwrap_part)
            self.assertIn("/run/vm/display", bwrap_part)
            self.assertIn("--unix-connect-only", ll_part)
            for pair in (("--ro", "/sandbox-display"), ("--rw", "/run/vm/display"),
                         ("--unix-connect", "/run/vm/display"),
                         ("--unix-connect", "/run/vm/xdg/wayland-0")):
                self.assertTrue(
                    any(ll_part[i:i + 2] == list(pair) for i in range(len(ll_part) - 1)),
                    f"missing {pair} in {ll_part}",
                )
            for i in range(len(ll_part) - 1):
                if ll_part[i] in ("--ro", "--unix-connect"):
                    self.assertFalse(ll_part[i + 1].startswith("/tmp/"))
            self.assertEqual(vmm_part[:8], [
                "/usr/bin/python3", "-I", "/sandbox-display", "wayland-socket",
                "/run/vm/xdg/wayland-0", "/run/vm/display/wayland-0",
                "sandbox-game-Demo", "/run/vm/sandbox-vm",
            ])

    def test_start_confined_render_server_namespaces_and_env(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cache = base / "cache"
            bpf = base / "venus.bpf"
            bpf.write_bytes(b"BPF")
            rs_a, rs_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self.addCleanup(rs_a.close)
            self.addCleanup(rs_b.close)

            captured = {}
            def fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env")
                return mock.Mock()

            with mock.patch.object(SUPERVISOR.os.path, "isfile", return_value=True), \
                 mock.patch.object(SUPERVISOR.os.path, "exists", return_value=True), \
                 mock.patch.object(SUPERVISOR.subprocess, "Popen", side_effect=fake_popen):
                SUPERVISOR.start_confined_render_server(
                    ROOT, rs_b.fileno(), cache, bpf, "/dev/dri/renderD128", False
                )

            cmd = captured["cmd"]
            sep1 = cmd.index("--")
            bwrap_part = cmd[:sep1]
            for flag in ("--unshare-all", "--unshare-user", "--disable-userns",
                         "--die-with-parent", "--new-session", "--seccomp"):
                self.assertIn(flag, bwrap_part)
            self.assertNotIn("/dev/kvm", bwrap_part)
            self.assertEqual(captured["env"]["HOME"], "/tmp")
            self.assertEqual(captured["env"]["XDG_CACHE_HOME"], "/cache")

    def test_vmm_seccomp_profile_blocks_userns_and_ptrace(self):
        r = subprocess.run(
            [str(repo_path("sandbox-seccomp")), "--vmm", sys.executable, "-c",
             "import ctypes, errno; libc = ctypes.CDLL(None, use_errno=True); "
             "assert libc.unshare(0x10000000) == -1 and ctypes.get_errno() == errno.EPERM; "
             "assert libc.ptrace(0, 0, 0, 0) == -1 and ctypes.get_errno() == errno.EPERM"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)


class SupervisorHelperTests(unittest.TestCase):
    def test_prepare_guest_root_net_pulse_and_ro_files(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            stage = base / "root"
            mid = base / "mid"
            mid.write_text("fedcba9876543210fedcba9876543210\n")
            hosts = base / "hosts"
            hosts.write_text("127.0.0.1 localhost custom.test\n")
            extra = base / "custom.cfg"
            extra.write_text("hello=1\n")

            SUPERVISOR.prepare_guest_root(
                stage, 1000, 1000, ["uid=1000", "exec=/bin/true"],
                mount_targets=("/compat",),
                guest_user="alice", guest_home="/home/alice",
                machine_id_file=str(mid), hosts_file=str(hosts),
                ro_files=[(str(extra), "/etc/custom.cfg")],
                enable_net=True, dns_addr="169.254.1.1", enable_pulse=True,
            )
            self.assertIn("alice:x:1000:1000:alice:/home/alice:/bin/sh", (stage / "etc/passwd").read_text())
            self.assertEqual((stage / "etc/machine-id").read_text(), "fedcba9876543210fedcba9876543210\n")
            self.assertIn("custom.test", (stage / "etc/hosts").read_text())
            self.assertEqual((stage / "etc/resolv.conf").read_text(), "nameserver 169.254.1.1\n")
            self.assertIn("hosts: files dns", (stage / "etc/nsswitch.conf").read_text())
            self.assertIn("enable-shm = no", (stage / "etc/pulse/client.conf").read_text())
            self.assertEqual((stage / "etc/custom.cfg").read_text(), "hello=1\n")
            self.assertTrue((stage / "compat").is_dir())
            self.assertTrue((stage / "home/alice").is_dir())

    def test_write_guest_wrapper_includes_agent_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            wrapper = Path(td) / "guest-run.sh"
            SUPERVISOR.write_guest_wrapper(
                wrapper, use_sommelier=False, use_xwayland=False, use_glamor=False,
                use_proton=False, use_pulse=True, use_discord=True, use_attach=True,
            )
            txt = wrapper.read_text()
            self.assertIn("/helpers/sandbox-vm-guest-agent", txt)
            self.assertIn("--pulse-socket /tmp/xdg-runtime/pulse/native", txt)
            self.assertIn("--discord-socket /tmp/xdg-runtime/discord-ipc-0", txt)
            self.assertIn("--attach-port 5004", txt)
            self.assertIn('kill "$AGENT_PID"', txt)
            starter = "--wine-starter /tmp/xdg-runtime/.wine-starter"
            self.assertIn(f"--attach-port 5004 {starter} ", txt)
            self.assertIn(f"python3 -I /helpers/sandbox-vm-guest-agent --scope-exec {starter} ", txt)

    def test_attach_service_answers_the_host_alone(self):
        import threading
        from importlib.machinery import SourceFileLoader
        agent = SourceFileLoader("guest_agent_cid", str(AGENT_BIN)).load_module()

        class Listener:
            def __init__(self, peers):
                self.peers = list(peers)

            def accept(self):
                if not self.peers:
                    raise OSError(errno.EBADF, "closed")
                if isinstance(self.peers[0], OSError):
                    raise self.peers.pop(0)
                return self.peers.pop(0)

        def accepted(cid, *before_it):
            ours, theirs = socket.socketpair()
            self.addCleanup(theirs.close)
            server = agent.AttachServer.__new__(agent.AttachServer)
            server.stop_event, server.unix_socket = threading.Event(), None
            server.srv, served = Listener([*before_it, (ours, (cid, 1234))]), []
            server._serve = lambda conn: (served.append(conn), conn.close())
            before = set(threading.enumerate())
            server._accept_loop()
            for thread in set(threading.enumerate()) - before:
                thread.join(5)
            return len(served), ours.fileno()

        self.assertEqual(accepted(2), (1, -1))          # the host
        self.assertEqual(accepted(3), (0, -1))          # the guest itself
        self.assertEqual(accepted(1), (0, -1))          # and by way of loopback
        # The game can use up what an accept needs; the port must not go free.
        short = [OSError(code, os.strerror(code)) for code in
                 (errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.ECONNABORTED)]
        self.assertEqual(accepted(2, *short), (1, -1))

    def test_guest_agent_bounds_what_the_game_can_open(self):
        import threading
        from unittest import mock
        from importlib.machinery import SourceFileLoader
        agent = SourceFileLoader("guest_agent_cap", str(AGENT_BIN)).load_module()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "pulse" / "native"
            with mock.patch.object(agent.UnixToVsockBridge, "_handle",
                                   lambda self, client: (release.wait(30), client.close())):
                bridge = agent.UnixToVsockBridge(path, 5002, threading.Event())
                clients, before = [], threading.active_count()
                try:
                    for _ in range(3 * 32):
                        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        clients.append(c)
                        c.connect(str(path))
                    # The last ones are refused: end of file, not a wait.
                    for c in clients[-8:]:
                        c.settimeout(3)
                        self.assertEqual(c.recv(1), b"")
                    self.assertLessEqual(threading.active_count() - before, 32)
                    # And room again once the others have ended.
                    release.set()
                    for c in clients:
                        c.settimeout(5)
                        self.assertEqual(c.recv(1), b"")
                    release.clear()
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as late:
                        late.connect(str(path))
                        late.settimeout(1)
                        with self.assertRaises(TimeoutError):
                            late.recv(1)
                finally:
                    release.set()
                    for c in clients:
                        c.close()
                    bridge.stop_event.set()
                    bridge.close()

        # Nor does a thread that cannot be started end the service.
        ours, theirs = socket.socketpair()
        with ours, theirs, mock.patch.object(agent.threading.Thread, "start",
                                             side_effect=RuntimeError("can't start new thread")):
            srv = mock.Mock()
            srv.accept.side_effect = [(ours, (2, 1)), OSError(errno.EBADF, "closed")]
            agent.accept_connections(srv, threading.Event(), 1, lambda conn: None)
            self.assertEqual(ours.fileno(), -1)

    def test_build_host_net_policy_and_stop_verifies_pasta_exe(self):
        from unittest import mock
        fake_addrs = json.dumps([{
            "ifname": "eth0",
            "link_type": "ether",
            "addr_info": [
                {"local": "192.168.1.50", "prefixlen": 24, "scope": "global"},
                {"local": "2001:db8::50", "prefixlen": 64, "scope": "global"},
                {"local": "198.51.100.7", "prefixlen": 24, "scope": "host"},
            ],
        }, {
            "ifname": "lo",
            "link_type": "loopback",
            "addr_info": [
                {"local": "127.0.0.1", "prefixlen": 8, "scope": "host"},
                {"local": "203.0.113.9", "prefixlen": 32, "scope": "global"},
                {"local": "203.0.113.10", "prefixlen": 32, "scope": "host"},
            ],
        }])

        def fake_run(cmd, **kwargs):
            if "addr" in cmd:
                return mock.Mock(stdout=fake_addrs)
            if "-6" in cmd:
                return mock.Mock(stdout=json.dumps([{"dst": "2001:db8:5:1::/64", "dev": "eth0"}]))
            return mock.Mock(stdout="[]")

        with mock.patch.object(SUPERVISOR.shutil, "which", return_value="/usr/sbin/ip"), \
             mock.patch.object(SUPERVISOR.subprocess, "run", side_effect=fake_run):
            _ip, has_v6, _dns, batches = SUPERVISOR.build_host_net_policy(
                "169.254.1.1", whole_lan=False,
                allowed_json='[["192.168.1.10/32", "tcp", "443"], ["2001:db8::10/128", "udp", "5353"]]',
            )
            self.assertTrue(has_v6)
            v4 = batches[4]
            self.assertIn("rule add priority 90 to 169.254.1.1 ipproto udp dport 53 lookup main", v4)
            self.assertIn("rule add priority 90 to 169.254.1.1 ipproto tcp dport 53 lookup main", v4)
            self.assertIn("rule add priority 94 to 192.168.1.50 prohibit", v4)
            self.assertIn("rule add priority 94 to 203.0.113.9 prohibit", v4)
            # Given with "scope host", and so not to be reached from elsewhere.
            self.assertIn("rule add priority 94 to 203.0.113.10 prohibit", v4)
            self.assertIn("rule add priority 94 to 198.51.100.7 prohibit", v4)
            self.assertNotIn("198.51.100.0/24", "\n".join(v4))
            self.assertNotIn("rule add priority 94 to 127.0.0.1 prohibit", v4)
            self.assertIn("rule add priority 95 to 192.168.1.10/32 ipproto tcp dport 443 lookup main", v4)
            self.assertIn("rule add priority 100 to 192.168.0.0/16 prohibit", v4)
            v6 = batches[6]
            self.assertIn("rule add priority 94 to 2001:db8::50 prohibit", v6)
            self.assertIn("rule add priority 95 to 2001:db8::10/128 ipproto udp dport 5353 lookup main", v6)
            for net in ("fc00::/7", "fec0::/10", "64:ff9b:1::/48", "64:ff9b::c0a8:0/112", "2002:c0a8::/32",
                        "64:ff9b::7f00:0/104", "::ffff:0:0/96", "::ffff:0:0:0/96"):
                self.assertIn(f"rule add priority 100 to {net} prohibit", v6)
            self.assertIn("rule add priority 94 to 64:ff9b::c0a8:132/128 prohibit", v6)
            self.assertIn("rule add priority 100 to 240.0.0.0/4 prohibit", v4)
            # The home's other networks, on public addresses.
            self.assertIn("rule add priority 100 to 2001:db8::/48 prohibit", v6)
            self.assertIn("rule add priority 100 to 2001:db8:5::/48 prohibit", v6)

            # Even with whole_lan=True, host IPs remain prohibited at priority 94.
            _ip2, _v6, _dns2, batches_lan = SUPERVISOR.build_host_net_policy(
                "169.254.1.1", whole_lan=True, allowed_json="[]",
                refused_json='["203.0.113.7/32"]',
            )
            self.assertIn("rule add priority 100 to 203.0.113.7/32 prohibit", batches_lan[4])
            self.assertNotIn("rule add priority 100 to 2001:db8::/48 prohibit", batches_lan[6])
            self.assertIn("rule add priority 100 to 64:ff9b::cb00:7107/128 prohibit", batches_lan[6])
            self.assertNotIn("rule add priority 100 to 64:ff9b:1::/48 prohibit", batches_lan[6])
            self.assertIn("rule add priority 94 to 192.168.1.50 prohibit", batches_lan[4])
            self.assertIn("rule add priority 94 to 2001:db8::50 prohibit", batches_lan[6])

        # Verify HostPolicyNet.stop() refuses to kill an unrelated process whose exe != pasta_bin,
        # and kills + unlinks pidfile when exe matches pasta_bin.
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            unrelated = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL)
            self.addCleanup(lambda: (unrelated.kill(), unrelated.wait()) if unrelated.poll() is None else None)

            fake_pasta = base / "my-pasta"
            import shutil as _sh
            _sh.copy2(_sh.which("sleep"), fake_pasta)
            fake_pasta.chmod(0o755)
            pasta_proc = subprocess.Popen([str(fake_pasta), "30"], stdin=subprocess.DEVNULL)
            self.addCleanup(lambda: (pasta_proc.kill(), pasta_proc.wait()) if pasta_proc.poll() is None else None)

            net = SUPERVISOR.HostPolicyNet.__new__(SUPERVISOR.HostPolicyNet)
            net.vmm_sock = None
            net.passt_proc = None
            net.pasta_bin = str(fake_pasta)
            net.owns_pidfile = False
            net.pasta_pidfile = base / "pasta.pid"
            net.pasta_pidfile.write_text(f"{unrelated.pid}\n")
            net.stop()
            time.sleep(0.1)
            self.assertIsNone(unrelated.poll(), "stop() must not kill unrelated process with recycled PID")

            net.owns_pidfile = True
            net.pasta_pidfile.write_text(f"{pasta_proc.pid}\n")
            net.stop()
            self.assertIsNotNone(pasta_proc.wait(timeout=3.0))
            self.assertFalse(net.pasta_pidfile.exists())

    def test_stage_bind_ro_files_nested_under_rw_and_colon_paths(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            helpers = base / "helpers"
            helpers.mkdir()
            f_game = base / "mod.ini"
            f_game.write_text("k=v\n")
            f_etc = base / "extra.conf"
            f_etc.write_text("e=1\n")
            f_tmp = base / "tmp.conf"
            f_tmp.write_text("t=1\n")

            stage_ro, tmp_links, nested = SUPERVISOR.stage_bind_ro_files(
                [[str(f_game), "/game/sub/mod.ini"], [str(f_etc), "/etc/extra.conf"],
                 [str(f_tmp), "/tmp/t.conf"]],
                ["/game", "/home/alice"],
                helpers,
            )
            self.assertEqual(len(nested), 1)
            self.assertTrue(nested[0].startswith("bind_ro=/.ro-mounts/f00_mod.ini:/game/sub/mod.ini"))
            self.assertIn((str(f_game.resolve()), "/.ro-mounts/f00_mod.ini"), stage_ro)
            self.assertIn((str(f_etc.resolve()), "/etc/extra.conf"), stage_ro)
            self.assertEqual(len(tmp_links), 1)
            self.assertEqual(tmp_links[0][1], "/tmp/t.conf")

            # A colon belongs to the path, on either side. In the manifest it
            # may only follow the first one, where the guest's init splits.
            f_colon = base / "Title: Sub.ini"
            f_colon.write_text("c=1\n")
            stage_ro, tmp_links, nested = SUPERVISOR.stage_bind_ro_files(
                [[str(f_colon), "/game/a: b.ini"], [str(f_colon), "/etc/a: b.ini"],
                 [str(f_colon), "/tmp/a: b.ini"]],
                ["/game"], helpers,
            )
            self.assertEqual(nested, ["bind_ro=/.ro-mounts/f00_Title__Sub.ini:/game/a: b.ini"])
            self.assertEqual(stage_ro, [
                (str(f_colon.resolve()), "/.ro-mounts/f00_Title__Sub.ini"),
                (str(f_colon.resolve()), "/etc/a: b.ini"),
            ])
            self.assertEqual(tmp_links, [("/helpers/rofile-2-Title: Sub.ini", "/tmp/a: b.ini")])
            with self.assertRaises(SystemExit):
                SUPERVISOR.stage_bind_ro_files([[str(f_colon), "relative"]], ["/game"], helpers)

            # Executable /tmp binds must be copied rather than symlinked in guest-run.sh
            # so $ORIGIN and /proc/self/exe stay in the target directory (e.g. NW.js /tmp/nwrun).
            wrapper = base / "guest-run.sh"
            SUPERVISOR.write_guest_wrapper(
                wrapper, False, False, False, False,
                tmp_ro_links=[("/helpers/rofile-0-nw", "/tmp/nwrun/Game")],
            )
            text = wrapper.read_text()
            self.assertIn("if [ -x /helpers/rofile-0-nw ]; then cp -p /helpers/rofile-0-nw /tmp/nwrun/Game", text)

    def test_wait_for_guest_exit_monitors_helper_crashes(self):
        from unittest import mock
        # 1. Normal EXIT code on control socket.
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        vmm = mock.Mock()
        vmm.poll.return_value = None
        rs = mock.Mock()
        rs.poll.return_value = None
        b.sendall(b"EXIT 7\n")
        self.assertEqual(SUPERVISOR.wait_for_guest_exit(a, vmm, rs_proc=rs, poll_interval=0.02), 7)

        # 2. virgl_render_server crash terminates VMM instead of hanging.
        c, d = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(c.close)
        self.addCleanup(d.close)
        vmm2 = mock.Mock()
        vmm2.poll.return_value = None
        rs2 = mock.Mock()
        rs2.poll.return_value = -11
        rs2.returncode = -11
        with mock.patch.object(SUPERVISOR, "terminate_proc") as term:
            rc = SUPERVISOR.wait_for_guest_exit(c, vmm2, rs_proc=rs2, poll_interval=0.02)
        self.assertEqual(rc, 1)
        term.assert_called_once_with(vmm2)

        # 3. passt crash terminates VMM instead of hanging.
        e, f = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(e.close)
        self.addCleanup(f.close)
        vmm3 = mock.Mock()
        vmm3.poll.return_value = None
        passt3 = mock.Mock()
        passt3.poll.return_value = 1
        passt3.returncode = 1
        with mock.patch.object(SUPERVISOR, "terminate_proc") as term:
            rc = SUPERVISOR.wait_for_guest_exit(e, vmm3, passt_proc=passt3, poll_interval=0.02)
        self.assertEqual(rc, 1)
        term.assert_called_once_with(vmm3)


class SupervisorLaunchTests(unittest.TestCase):
    """The supervisor's main(), with a program in place of the VMM."""

    # Waits, answers as the guest does, and takes its time to end.
    VMM = """
import signal, socket, sys, time
def end(*_):
    time.sleep(1)
    sys.exit(0)
signal.signal(signal.SIGTERM, end)
print("up", flush=True)
sys.stdin.readline()
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sys.argv[1])
s.sendall(b"BOOT_READY\\n")
time.sleep(60)
"""
    DRIVER = """
import subprocess, sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
sup = SourceFileLoader("sup", sys.argv[1]).load_module()
base, vmm = Path(sys.argv[2]), sys.argv[3]
is_file = Path.is_file
Path.is_file = lambda self: self.name == "vmlinuz" or is_file(self)
sup.compile_vmm_seccomp = lambda *a: None
def start(*args, **kwargs):
    (base / "manifest").write_bytes((args[4] / "etc/sandbox-vm-manifest").read_bytes())
    (base / "binds").write_text(repr(args[5]))
    return subprocess.Popen([sys.executable, "-c", vmm, str(args[8])], stdin=sys.stdin)
sup.start_confined_vmm = start
sys.argv[1:] = ["--gpu-shm-mib", "0", "--skip-gpu-probe", "--name", "bootvm", "--", "/bin/true"]
sup.main()
"""

    def launch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        microvm = self.base / "repo" / "microvm"
        microvm.mkdir(parents=True)
        for name in ("sandbox-vm-supervisor", "sandbox-vm-guest-agent"):
            (microvm / name).write_bytes((ROOT / "microvm" / name).read_bytes())
        for name in ("sandbox-vm", "sandbox-vm-init", "sandbox-vm-gpu-probe"):
            (microvm / name).write_text("")
        (microvm / "sandbox-vm-initramfs").write_text("#!/bin/sh\necho /dev/null\n")
        (microvm / "sandbox-vm-initramfs").chmod(0o755)
        runtime = self.base / "rt"
        runtime.mkdir(mode=0o700)
        self.record = runtime / "sandbox-vm" / "bootvm.json"
        env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), HOME=str(self.base),
                   TMPDIR=str(self.base))
        proc = subprocess.Popen(
            [sys.executable, "-W", "ignore", "-c", self.DRIVER,
             str(microvm / "sandbox-vm-supervisor"), str(self.base), self.VMM],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        self.addCleanup(lambda: [f.close() for f in (proc.stdin, proc.stdout, proc.stderr)])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        if proc.stdout.readline() != "up\n":
            self.fail(proc.communicate(timeout=10)[1])
        return proc

    def until(self, condition, message):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.02)

    def test_a_vm_can_be_found_from_its_start_to_its_end(self):
        proc = self.launch()
        # While it boots, without a socket to attach to.
        self.until(self.record.exists, "no launch record while the VM boots")
        booting = json.loads(self.record.read_text())
        self.assertEqual((booting["name"], booting["supervisor_pid"], booting["attach_sock"]),
                         ("bootvm", proc.pid, ""))
        proc.stdin.write("go\n")
        proc.stdin.flush()
        self.until(lambda: json.loads(self.record.read_text())["attach_sock"],
                   "no attach socket once the guest is up")
        # And until the VMM has ended, which takes this one a second.
        def vmm_runs():
            try:
                return SUPERVISOR.proc_start_time(booting["vmm_pid"]) == booting["vmm_start"]
            except FileNotFoundError:
                return False
        proc.terminate()
        seen = 0
        while vmm_runs():
            # Gone in the meantime at most together with the VMM.
            self.assertTrue(self.record.exists() or not vmm_runs(),
                            "the launch record was gone before the VMM")
            seen += 1
            time.sleep(0.02)
        self.assertGreater(seen, 10)
        self.assertEqual(proc.wait(timeout=10), 143)
        self.assertFalse(self.record.exists())


class GuestAgentAndAttachTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.rt = self.base / "rt"
        self.rt.mkdir(mode=0o700)
        self.home = self.base / "home"
        self.home.mkdir()
        self.sock = self.rt / "sandbox-vm" / "a-test" / "s"
        self.sock.parent.mkdir(parents=True, mode=0o700)
        self.ready = self.base / "agent.ready"
        self.agent = subprocess.Popen(
            [sys.executable, "-I", str(AGENT_BIN),
             "--attach-unix-socket", str(self.sock),
             "--ready-file", str(self.ready)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._stop_agent)
        deadline = time.monotonic() + 5.0
        while not self.ready.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.ready.is_file(), "guest agent did not become ready")

    def _stop_agent(self):
        if self.agent.poll() is None:
            self.agent.terminate()
            try:
                self.agent.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.agent.kill()
                self.agent.wait(timeout=2.0)
        for stream in (self.agent.stdout, self.agent.stderr):
            if stream is not None:
                stream.close()

    def _write_record(self, name="testvm", proc=None, proton=False, has_tools=True):
        p = proc or self.agent
        start = SUPERVISOR.proc_start_time(p.pid)
        rec = {
            "name": name,
            "supervisor_pid": p.pid,
            "supervisor_start": start,
            "vmm_pid": p.pid,
            "vmm_start": start,
            "capture_dir": str(self.home / "game-sandboxes" / name),
            "proton": proton,
            "has_tools": has_tools,
            "attach_sock": str(self.sock),
            "guest_home": str(self.home),
        }
        (self.home / "game-sandboxes" / name).mkdir(parents=True, exist_ok=True)
        rpath = self.rt / "sandbox-vm" / f"{name}.json"
        rpath.write_text(json.dumps(rec))
        return rpath

    def _env(self):
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["XDG_RUNTIME_DIR"] = str(self.rt)
        env["XDG_CONFIG_HOME"] = str(self.base / "cfg")
        return env

    def test_attach_list_exec_put_and_stale_pruning(self):
        self._write_record("testvm", proton=True)
        # Also write a stale record with impossible start time and verify it is pruned.
        stale = self.rt / "sandbox-vm" / "stalevm.json"
        stale.write_text(json.dumps({
            "name": "stalevm", "supervisor_pid": os.getpid(), "supervisor_start": 999999999999,
            "vmm_pid": os.getpid(), "vmm_start": 999999999999,
            "attach_sock": str(self.sock), "proton": False, "has_tools": False,
        }))

        listed = subprocess.run([str(SANDBOX_ATTACH), "--list"], env=self._env(),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("testvm", listed.stdout)
        self.assertIn("proton", listed.stdout)
        self.assertNotIn("stalevm", listed.stdout)
        self.assertFalse(stale.exists(), "stale launch record should be pruned")

        # --exec: stdout, stderr, stdin piping, and non-zero exit code propagation.
        ex = subprocess.run(
            [str(SANDBOX_ATTACH), "--name", "testvm", "--exec", "--",
             "/bin/sh", "-c", "cat; echo err_line >&2; exit 7"],
            input="hello-vm\n", env=self._env(), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(ex.returncode, 7)
        self.assertEqual(ex.stdout, "hello-vm\n")
        self.assertIn("err_line", ex.stderr)

        # --put: atomic write of a file through the framed stream protocol.
        src = self.base / "save.dat"
        src.write_bytes(b"SAVE_DATA_12345\n")
        dst = self.base / "target-save.dat"
        put = subprocess.run(
            [str(SANDBOX_ATTACH), "--name", "testvm", "--put", str(src), str(dst)],
            env=self._env(), capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(put.returncode, 0, put.stderr)
        self.assertEqual(dst.read_bytes(), b"SAVE_DATA_12345\n")
        self.assertIn(f"put {dst}", put.stdout)

    def test_only_a_windows_program_is_asked_for_as_one(self):
        self._write_record("testvm", proton=True)
        self.sock.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(str(self.sock))
            srv.listen(1)
            srv.settimeout(10)
            for args, wine in ((["--exec", "--", "/bin/true"], False),
                               (["/game/tool.exe"], True)):
                client = subprocess.Popen([str(SANDBOX_ATTACH), "--name", "testvm", *args],
                                          stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          env=self._env())
                try:
                    conn, _ = srv.accept()
                    with conn:
                        size = struct.unpack("!BI", conn.recv(5, socket.MSG_WAITALL))[1]
                        req = json.loads(conn.recv(size, socket.MSG_WAITALL))
                finally:
                    client.wait(timeout=10)
                self.assertIs(req["wine"], wine)

    def test_attach_follows_no_link_to_another_socket(self):
        self._write_record("testvm")
        other = self.base / "other.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(str(other))
            srv.listen(4)
            srv.settimeout(2)
            self.sock.unlink()
            self.sock.symlink_to(other)
            client = subprocess.Popen(
                [str(SANDBOX_ATTACH), "--name", "testvm", "--exec", "--", "/bin/true"],
                stdin=subprocess.DEVNULL, env=self._env(), stderr=subprocess.PIPE, text=True)
            try:
                with self.assertRaises(TimeoutError):
                    srv.accept()[0].close()
                self.assertNotEqual(client.wait(timeout=10), 0)
                self.assertIn("is not a socket", client.stderr.read())
            finally:
                client.kill()
                client.wait()
                client.stderr.close()

    def test_attach_pty_shell_and_oversized_frame_rejection(self):
        self._write_record("testvm")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            proc = subprocess.Popen(
                [str(SANDBOX_ATTACH), "--name", "testvm", "--shell"],
                stdin=slave, stdout=slave, stderr=slave, env=self._env(),
                close_fds=True,
            )
        finally:
            os.close(slave)
        os.write(master, b"echo PTY_OK_42; exit 0\n")
        out = bytearray()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        proc.wait(timeout=5.0)
        os.set_blocking(master, False)
        while True:
            try:
                chunk = os.read(master, 4096)
                if not chunk:
                    break
                out += chunk
            except OSError:
                break
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"PTY_OK_42", out)

        # Oversized request frame must be rejected cleanly.
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        s.settimeout(5.0)
        s.connect(str(self.sock))
        s.sendall(struct.pack("!BI", 0x01, 512 * 1024))
        hdr = s.recv(5)
        self.assertEqual(len(hdr), 5)
        mtype, length = struct.unpack("!BI", hdr)
        self.assertEqual(mtype, 0x14)  # MSG_ERROR
        self.assertIn(b"frame too large", s.recv(length))

    def test_sandbox_game_list_and_stop_microvm(self):
        dummy = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: dummy.kill() if dummy.poll() is None else None)
        self._write_record("stopme", proc=dummy)

        lst = subprocess.run([str(SANDBOX_GAME), "--list"], env=self._env(),
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(lst.returncode, 0, lst.stderr)
        self.assertRegex(lst.stdout, r"stopme\s+.*\srunning")

        stp = subprocess.run([str(SANDBOX_GAME), "--stop", "stopme"], env=self._env(),
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(stp.returncode, 0, stp.stderr)
        self.assertIn("stopped stopme", stp.stdout)
        self.assertIsNotNone(dummy.wait(timeout=5.0))
        self.assertTrue((self.home / "game-sandboxes" / "stopme" / ".stopped").exists())

    def test_a_paused_microvm_gets_to_end_as_it_should(self):
        # The supervisor handles SIGTERM, which it cannot while it is frozen
        # for want of disk space: --stop would kill it with its mounts in place.
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not os.path.exists(f"{runtime}/systemd/private"):
            self.skipTest("no systemd user manager")
        manager = {k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        ready, ended = self.base / "ready", self.base / "ended"
        unit = f"sandbox-game-paused-{os.getpid()}.scope"
        supervisor = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit, "--",
             sys.executable, "-c",
             "import pathlib, signal, sys, time\n"
             f"end = lambda *_: (pathlib.Path({str(ended)!r}).touch(), sys.exit(0))\n"
             "signal.signal(signal.SIGTERM, end)\n"
             f"pathlib.Path({str(ready)!r}).touch()\n"
             "time.sleep(60)"], stdin=subprocess.DEVNULL, env=manager)
        self.addCleanup(supervisor.wait)
        self.addCleanup(supervisor.kill)
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if subprocess.run(["systemctl", "--user", "freeze", unit], env=manager,
                          capture_output=True).returncode:
            self.skipTest("no scope that can be frozen here")
        self._write_record("paused", proc=supervisor)
        # Its records are in a folder of the test's own; the manager is not.
        bindir = self.base / "bin"
        bindir.mkdir()
        (bindir / "systemctl").write_text(
            f"#!/bin/sh\nunset DBUS_SESSION_BUS_ADDRESS\nXDG_RUNTIME_DIR={runtime} "
            f'exec {shutil.which("systemctl")} "$@"\n')
        (bindir / "systemctl").chmod(0o755)
        env = dict(self._env(), PATH=f"{bindir}:{os.environ['PATH']}")
        stopped = subprocess.run([str(SANDBOX_GAME), "--stop", "paused"], env=env,
                                 capture_output=True, text=True, timeout=20)
        self.assertIn("stopped paused", stopped.stdout, stopped.stderr)
        supervisor.wait(timeout=10)
        self.assertTrue(ended.exists(), "it was killed before it could clean up")

    def test_scope_exec_blocks_signaling_and_ptracing_agent(self):
        probe = (
            "import ctypes, errno, os; "
            f"target = {self.agent.pid}; "
            "libc = ctypes.CDLL(None, use_errno=True); "
            "blocked_kill = False\n"
            "try:\n"
            "    os.kill(target, 0)\n"
            "except PermissionError:\n"
            "    blocked_kill = True\n"
            "assert blocked_kill, 'kill(agent, 0) was not blocked'\n"
            "rc = libc.ptrace(16, target, 0, 0)\n"
            "assert rc == -1 and ctypes.get_errno() == errno.EPERM, (rc, ctypes.get_errno())\n"
        )
        r = subprocess.run(
            [sys.executable, "-I", str(AGENT_BIN), "--scope-exec", "--",
             sys.executable, "-c", probe],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def _agent_with_starter(self):
        """An agent of the test's own, with its socket and that of its
        starter for Windows programs."""
        sock, starter = (Path(tempfile.mkdtemp(dir=self.base)) / n for n in ("s", "wine-starter"))
        ready = self.base / f"{sock.parent.name}.ready"
        agent = subprocess.Popen(
            [sys.executable, "-I", str(AGENT_BIN), "--attach-unix-socket", str(sock),
             "--wine-starter", str(starter), "--ready-file", str(ready)],
            stdin=subprocess.DEVNULL)
        self.addCleanup(agent.wait)
        self.addCleanup(agent.kill)
        deadline = time.monotonic() + 5
        while not ready.exists() and agent.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "guest agent did not become ready")
        return agent, sock, starter

    def test_windows_programs_reach_the_game_and_not_the_agent(self):
        agent, sock, starter = self._agent_with_starter()
        pidfile = self.base / "game.pid"
        game = subprocess.Popen(
            [sys.executable, "-I", str(AGENT_BIN), "--scope-exec",
             "--wine-starter", str(starter), "--",
             sys.executable, "-c",
             "import ctypes, os, time\n"
             # Yama's own limit is not what is tested here.
             "ctypes.CDLL(None).prctl(0x59616d61, ctypes.c_ulong(-1), 0, 0, 0)\n"
             f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
             "time.sleep(60)"],
            stdin=subprocess.DEVNULL)
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        deadline = time.monotonic() + 10
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        game_pid = int(pidfile.read_text())
        self.assertFalse(starter.exists(), "the game could connect to the starter's socket")

        probe = self.base / "probe"
        probe.write_text(f"""#!{sys.executable} -I
import ctypes, os
libc = ctypes.CDLL(None, use_errno=True)
def reaches(pid):
    try:
        os.kill(pid, 0)
        signals = True
    except PermissionError:
        signals = False
    traces = libc.ptrace(16, pid, 0, 0) == 0        # PTRACE_ATTACH
    if traces:
        os.waitpid(pid, 0)
        libc.ptrace(17, pid, 0, 0)
    return signals, traces
print("agent", *reaches({agent.pid}), "game", *reaches({game_pid}))
""")
        probe.chmod(0o755)
        def ask(wine):
            req = json.dumps({"argv": [str(probe)], "terminal": False, "wine": wine}).encode()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(10)
                s.connect(str(sock))
                s.sendall(struct.pack("!BI", 0x01, len(req)) + req)
                out = b""
                while b"\x13" not in out:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    out += chunk
                return out.decode("latin-1")

        self.assertIn("agent False False game True True", ask(True))
        self.assertIn("game True True", ask(False))
        # This was started without what ends the session (see below).
        os.kill(game_pid, signal.SIGKILL)
        self.assertEqual(game.wait(timeout=10), 128 + signal.SIGKILL)

    def _session(self, command):
        """guest-run.sh for a Proton game, with paths that work here. Its
        wineserver -w lasts until the file "wine-ended" is there. Returns its
        process, the folder it runs in and what finds the agent and starter."""
        base = Path(tempfile.mkdtemp(dir=self.base))
        (base / "prefix/pfx").mkdir(parents=True)
        wineserver = base / "wineserver"
        wineserver.write_text(f"#!/bin/sh\n: > {base}/waiting\nuntil [ -e {base}/wine-ended ]; do sleep 0.05; done\n")
        wineserver.chmod(0o755)
        wrapper = base / "guest-run.sh"
        SUPERVISOR.write_guest_wrapper(wrapper, use_sommelier=False, use_xwayland=False,
                                       use_glamor=False, use_proton=True, use_attach=True)
        text = wrapper.read_text()
        for there, here in (("/helpers/sandbox-vm-guest-agent", AGENT_BIN),
                            ("--attach-port 5004", f"--attach-unix-socket {base}/s"),
                            ("/tmp/xdg-runtime", base / "rt"),
                            ("/proton/files/bin/wineserver", wineserver)):
            self.assertIn(there, text)
            text = text.replace(there, str(here))
        wrapper.write_text(text)
        session = subprocess.Popen(
            [str(wrapper), "/bin/sh", "-c", command], cwd=base, stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
            env={**os.environ, "STEAM_COMPAT_DATA_PATH": str(base / "prefix")})

        def end():
            # In a VM its PID 1 does this once guest-run.sh has ended.
            try:
                os.killpg(session.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            session.wait()
        self.addCleanup(end)

        def find(option):
            """The one that does the work, and not what may watch over it."""
            found = {}
            for stat in Path("/proc").glob("[0-9]*/stat"):
                try:
                    words = (stat.parent / "cmdline").read_bytes().split(b"\0")
                    if option.encode() in words and f"{base}/rt/.wine-starter".encode() in words:
                        found[int(stat.parent.name)] = int(stat.read_text().rsplit(")", 1)[1].split()[1])
                except OSError:
                    pass
            pids = [pid for pid in found if pid not in found.values()]
            self.assertEqual(len(pids), 1, found)
            return pids[0]
        return session, base, find

    def _wait_for(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), f"no {path.name}")

    def test_the_session_ends_with_the_agent_whose_port_is_then_free(self):
        for phase in ("the game runs", "its starter is stopped", "the game ended and wine did not",
                      "what watches the agent is killed"):
            with self.subTest(phase):
                command = ": > started; exec sleep 60"
                if phase == "the game ended and wine did not":
                    command = "exit 0"
                session, base, find = self._session(command)
                self._wait_for(base / ("waiting" if command == "exit 0" else "started"))
                if phase == "its starter is stopped":
                    # As a Windows program, which the game can take over, may do.
                    os.kill(find("--scope-exec"), signal.SIGSTOP)
                victim = find("--attach-unix-socket")
                if phase == "what watches the agent is killed":
                    victim = int(Path(f"/proc/{victim}/stat").read_text().rsplit(")", 1)[1].split()[1])
                    self.assertNotEqual(victim, session.pid)
                os.kill(victim, signal.SIGKILL)
                self.assertEqual(session.wait(timeout=10), -signal.SIGKILL)

    def test_the_session_waits_for_wine_unless_the_starter_was_killed(self):
        for sig in (signal.SIGKILL, signal.SIGUSR1):
            with self.subTest(sig):
                session, base, find = self._session(": > started; exec sleep 60")
                self._wait_for(base / "started")
                os.kill(find("--scope-exec"), sig)
                self.assertEqual(session.wait(timeout=10), 128 + sig)
        # A game that ended by itself leaves Wine time to save its registry,
        # even one that was killed.
        for command, status in (("exit 7", 7), ("kill -KILL $$", 128 + signal.SIGKILL)):
            with self.subTest(command):
                session, base, find = self._session(command)
                self._wait_for(base / "waiting")
                time.sleep(0.3)
                self.assertIsNone(session.poll())
                find("--attach-unix-socket")
                (base / "wine-ended").touch()
                self.assertEqual(session.wait(timeout=10), status)

    def test_starter_for_windows_programs_exits_as_the_game_did(self):
        for command, status in (("exit 7", 7), ("kill -TERM $$", 128 + signal.SIGTERM)):
            _agent, _sock, starter = self._agent_with_starter()
            r = subprocess.run(
                [sys.executable, "-I", str(AGENT_BIN), "--scope-exec",
                 "--wine-starter", str(starter), "--", "/bin/sh", "-c", command],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, status, r.stderr)

    def test_malformed_attach_requests_end_nothing(self):
        import threading
        from importlib.machinery import SourceFileLoader
        agent = SourceFileLoader("guest_agent_bad", str(AGENT_BIN)).load_module()

        def session(*frames):
            """What a session answers, whose client stays connected."""
            ours, theirs = socket.socketpair()
            before = set(threading.enumerate())
            with ours, theirs:
                theirs.settimeout(10)
                for mtype, payload in frames:
                    agent.send_frame(theirs, mtype, payload)
                served = threading.Thread(target=agent.handle_attach_client, args=(ours,))
                served.start()
                answers = []
                while not answers or answers[-1][0] not in (agent.MSG_EXIT, agent.MSG_ERROR):
                    answers.append(agent.recv_frame(theirs))
                served.join(5)
                left = [t for t in set(threading.enumerate()) - before if t.join(2) or t.is_alive()]
            return answers, left

        for request in (b"[]", b"3", b'"x"', b"null"):
            answers, _ = session((agent.MSG_REQ, request))
            self.assertEqual(answers, [(agent.MSG_ERROR, b"invalid argv")])
        for terminal in (False, True):
            answers, left = session(
                (agent.MSG_REQ, json.dumps({"argv": ["/bin/sh", "-c", "sleep 0.5; echo fine"],
                                            "terminal": terminal}).encode()),
                (agent.MSG_SIGNAL, b"[]"), (agent.MSG_SIGNAL, b"2"))
            self.assertIn(b"fine", answers[0][1])
            self.assertEqual(json.loads(answers[-1][1]), {"status": 0})
            self.assertEqual(left, [], "the reader outlived the session")

    def test_attach_pipe_disconnect_kills_orphan_and_pty_bad_size(self):
        pidfile = self.base / "orphan.pid"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        s.connect(str(self.sock))
        req = {
            "argv": ["/bin/sh", "-c", f"echo $$ > {pidfile}; exec sleep 30"],
            "terminal": False,
        }
        payload = json.dumps(req).encode("utf-8")
        s.sendall(struct.pack("!BI", 0x01, len(payload)) + payload)
        deadline = time.monotonic() + 5.0
        while not (pidfile.is_file() and pidfile.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.is_file(), "attached pipe command did not start")
        child_pid = int(pidfile.read_text().strip())
        # Disconnect abruptly without waiting for exit.
        s.close()
        deadline = time.monotonic() + 5.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "non-TTY attached process should receive SIGHUP on disconnect")

        # Malformed non-numeric size in PTY request must not crash the agent.
        s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s2.close)
        s2.settimeout(5.0)
        s2.connect(str(self.sock))
        req2 = {"argv": ["/bin/sh", "-c", "echo BAD_SIZE_OK"], "terminal": True, "size": ["bad", None]}
        p2 = json.dumps(req2).encode("utf-8")
        s2.sendall(struct.pack("!BI", 0x01, len(p2)) + p2)
        seen_exit = False
        while True:
            hdr = s2.recv(5)
            if not hdr:
                break
            mtype, length = struct.unpack("!BI", hdr)
            body = b""
            while len(body) < length:
                body += s2.recv(length - len(body))
            if mtype == 0x13:
                seen_exit = True
                break
        self.assertTrue(seen_exit)

    def test_attach_non_tty_signal_self_pipe_and_malformed_exit(self):
        # 1. Non-TTY SIGINT forwarding via self-pipe (no lock deadlock).
        self._write_record("testvm")
        ready_f = self.base / "sig.ready"
        proc = subprocess.Popen(
            [str(SANDBOX_ATTACH), "--name", "testvm", "--exec", "--",
             "/bin/sh", "-c", f"trap 'echo GOT_INT; exit 42' INT; touch {ready_f}; sleep 10"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self._env(), text=True,
        )
        def _cleanup_proc():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            for st in (proc.stdin, proc.stdout, proc.stderr):
                if st is not None:
                    st.close()
        self.addCleanup(_cleanup_proc)
        deadline = time.monotonic() + 5.0
        while not ready_f.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready_f.is_file())
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=5.0)
        self.assertEqual(proc.returncode, 42, f"stdout={out!r} stderr={err!r}")
        self.assertIn("GOT_INT", out)

        # 2. Malformed MSG_EXIT frames from an untrusted guest must not crash VM_CLIENT.
        for bad_payload in (b"not-json", b'{"status":"oops"}', b'{"status":true}'):
            bad_sock = self.rt / "sandbox-vm" / "a-bad" / "s"
            bad_sock.parent.mkdir(parents=True, exist_ok=True)
            if bad_sock.exists():
                bad_sock.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(bad_sock))
            srv.listen(1)

            def serve_once(sock_obj=srv, payload_bytes=bad_payload):
                try:
                    c, _ = sock_obj.accept()
                    with c:
                        c.recv(4096)
                        c.sendall(struct.pack("!BI", 0x13, len(payload_bytes)) + payload_bytes)
                finally:
                    sock_obj.close()

            import threading as _th
            t = _th.Thread(target=serve_once, daemon=True)
            t.start()

            rec = {
                "name": "badvm",
                "supervisor_pid": self.agent.pid,
                "supervisor_start": SUPERVISOR.proc_start_time(self.agent.pid),
                "vmm_pid": self.agent.pid,
                "vmm_start": SUPERVISOR.proc_start_time(self.agent.pid),
                "capture_dir": str(self.home / "game-sandboxes" / "badvm"),
                "proton": False,
                "has_tools": False,
                "attach_sock": str(bad_sock),
                "guest_home": str(self.home),
            }
            (self.rt / "sandbox-vm" / "badvm.json").write_text(json.dumps(rec))
            r = subprocess.run(
                [str(SANDBOX_ATTACH), "--name", "badvm", "--exec", "--", "/bin/true"],
                stdin=subprocess.DEVNULL, env=self._env(),
                capture_output=True, text=True, timeout=10,
            )
            t.join(timeout=2.0)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("malformed exit message", r.stderr)
            self.assertNotIn("Traceback", r.stderr)

    def test_proc_alive_match_rejects_none_start_and_zombies_and_prunes_orphans(self):
        self._write_record("testvm")
        # Record missing vmm_start (None) must be rejected and pruned.
        none_rec = self.rt / "sandbox-vm" / "nonestart.json"
        none_rec.write_text(json.dumps({
            "name": "nonestart", "supervisor_pid": self.agent.pid, "supervisor_start": None,
            "vmm_pid": self.agent.pid, "vmm_start": None,
            "attach_sock": str(self.sock), "proton": False, "has_tools": False,
        }))
        # Unreaped zombie child must be rejected and pruned.
        zombie = subprocess.Popen(["/bin/true"], stdin=subprocess.DEVNULL)
        self.addCleanup(zombie.wait)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = Path(f"/proc/{zombie.pid}/stat").read_text()
            if st[st.rfind(")") + 2:].split()[0] == "Z":
                break
            time.sleep(0.02)
        z_start = SUPERVISOR.proc_start_time(zombie.pid)
        z_rec = self.rt / "sandbox-vm" / "zombievm.json"
        z_rec.write_text(json.dumps({
            "name": "zombievm", "supervisor_pid": zombie.pid, "supervisor_start": z_start,
            "vmm_pid": zombie.pid, "vmm_start": z_start,
            "attach_sock": str(self.sock), "proton": False, "has_tools": False,
        }))
        # Orphaned a-<deadpid> dir must be pruned.
        orphan_dir = self.rt / "sandbox-vm" / "a-99999999"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / "s").touch()

        listed = subprocess.run([str(SANDBOX_ATTACH), "--list"], env=self._env(),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("testvm", listed.stdout)
        self.assertNotIn("nonestart", listed.stdout)
        self.assertNotIn("zombievm", listed.stdout)
        self.assertFalse(none_rec.exists())
        self.assertFalse(z_rec.exists())
        self.assertFalse(orphan_dir.exists())
        self.assertTrue(self.sock.parent.exists())


class IsolationPreferencesAndCliTests(unittest.TestCase):
    def test_cfg_isolation_and_pref_flags_scoped_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "cfg"
            (cfg / "sandbox-game" / "games").mkdir(parents=True)
            (cfg / "sandbox-game" / "defaults").write_text("virtual_gpu=1\n")
            (cfg / "sandbox-game" / "games" / "g1").write_text(
                "isolation=microvm\nvm_memory=12G\nvm_cpus=6\n"
            )
            (cfg / "sandbox-game" / "games" / "g2").write_text("net=1\n")
            env = os.environ.copy()
            env["XDG_CONFIG_HOME"] = str(cfg)

            # g1 sets isolation=microvm -> must NOT inherit default virtual_gpu=1!
            r1 = subprocess.run(
                ["bash", "-c", f'. "{SANDBOX_LIB}"; NAME=g1; echo "ISO=$(cfg_isolation)"; pref_flags 0; printf "%s\\n" "${{FLAG[@]}}"'],
                env=env, capture_output=True, text=True, check=True,
            )
            lines1 = r1.stdout.splitlines()
            self.assertIn("ISO=microvm", lines1)
            self.assertIn("--microvm", lines1)
            self.assertIn("--vm-memory=12G", lines1)
            self.assertIn("--vm-cpus=6", lines1)
            self.assertNotIn("--virtual-gpu", lines1)

            # g2 leaves isolation unset -> inherits legacy default virtual_gpu=1 as vtest.
            r2 = subprocess.run(
                ["bash", "-c", f'. "{SANDBOX_LIB}"; NAME=g2; echo "ISO=$(cfg_isolation)"; pref_flags 0; printf "%s\\n" "${{FLAG[@]}}"'],
                env=env, capture_output=True, text=True, check=True,
            )
            lines2 = r2.stdout.splitlines()
            self.assertIn("ISO=vtest", lines2)
            self.assertIn("--virtual-gpu", lines2)
            self.assertNotIn("--microvm", lines2)

    def test_microvm_cli_refusals_and_check(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            gdir = base / "game"
            gdir.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(base / "home")
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_RUNTIME_DIR"] = str(base / "rt")
            (base / "home").mkdir()
            (base / "rt").mkdir(mode=0o700)

            cases = [
                (["--microvm", "--virtual-gpu"], "--microvm cannot be combined with --virtual-gpu"),
                (["--microvm", "--host-x11"], "--microvm cannot be combined with --host-x11"),
                (["--microvm", "--hosts-writable"], "--microvm does not support --hosts-writable"),
                (["--microvm", "--wayland-x11"], "--microvm does not support --wayland-x11"),
                (["--microvm", "--vm-memory", "abc"], "--vm-memory must be"),
                (["--microvm", "--vm-memory", "256M"], "--vm-memory must be at least 512M"),
                (["--microvm", "--vm-memory", "2048G"], "--vm-memory must be at most 1024G"),
                (["--microvm", "--vm-memory", "999999999999999999999G"], "--vm-memory must be at most 1024G"),
                (["--microvm", "--vm-cpus", "0"], "--vm-cpus must be"),
            ]
            for flags, expected in cases:
                r = subprocess.run(
                    [str(SANDBOX_GAME), *flags, str(gdir), "/bin/true"],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(r.returncode, 0, f"expected failure for {flags}")
                self.assertIn(expected, r.stderr)

            # Align dialog and prefs_save bounds (512M..1024G).
            dialog = load_script("sandbox_game_dialog_bounds", repo_path("sandbox-game-dialog"))
            self.assertIsNotNone(dialog.vm_memory_error("256M"))
            self.assertIsNotNone(dialog.vm_memory_error("2048G"))
            self.assertIsNone(dialog.vm_memory_error("512M"))
            self.assertIsNone(dialog.vm_memory_error("1024G"))
            for bad_mem in ("256M", "2048G"):
                r = subprocess.run(
                    ["bash", "-c", f'. "{SANDBOX_LIB}"; NAME=gmem; prefs_save'],
                    input=json.dumps({"scope": "game", "vm_memory": bad_mem}),
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(r.returncode, 0, f"prefs_save should reject {bad_mem}")

            # SANDBOX_GPU_CARD=1 and SANDBOX_SEPARATE_UID=1/systemd refusals.
            for k, v, expected in (
                ("SANDBOX_GPU_CARD", "1", "SANDBOX_GPU_CARD=1"),
                ("SANDBOX_SEPARATE_UID", "1", "SANDBOX_SEPARATE_UID=1"),
                ("SANDBOX_SEPARATE_UID", "systemd", "SANDBOX_SEPARATE_UID=systemd"),
            ):
                e2 = env.copy()
                e2[k] = v
                r = subprocess.run(
                    [str(SANDBOX_GAME), "--microvm", "--headless", str(gdir), "/bin/true"],
                    env=e2, capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(expected, r.stderr)

            # --check prints a microvm status line and recognizes isolation=microvm
            # satisfying require=audio when no sandbox-pulse socket exists.
            (base / "cfg" / "sandbox-game" / "games").mkdir(parents=True, exist_ok=True)
            (base / "cfg" / "sandbox-game" / "games" / "mvmgame").write_text(
                "isolation=microvm\nrequire=audio\n"
            )
            (base / "cfg" / "sandbox-game" / "defaults").write_text("require=audio\n")
            (base / "cfg" / "sandbox-game" / "games" / "mvm2").write_text("isolation=microvm\n")
            chk = subprocess.run([str(SANDBOX_GAME), "--check"], env=env,
                                 capture_output=True, text=True, timeout=15)
            self.assertRegex(chk.stdout, r"(?m)^\s*(ok|--)\s+microvm\s+--microvm ")
            # Met, but for what a microVM needs of the machine.
            end = "$" if re.search(r"(?m)^\s*ok\s+microvm ", chk.stdout) \
                else "; cannot launch here: isolation: --microvm is unavailable$"
            self.assertRegex(chk.stdout, rf"(?m)^\s*\S+\s+require\s+mvmgame: audio{end}")
            self.assertRegex(chk.stdout, rf"(?m)^\s*\S+\s+require\s+mvm2: audio{end}")

    def test_supervisor_ends_with_its_launcher(self):
        # The one that started it, and one further up: killed, neither says so.
        code = ("import os, signal, sys, time\n"
                f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                "import test_microvm\n"
                "def ended(*_): print('ended', flush=True); os._exit(0)\n"
                "signal.signal(signal.SIGTERM, ended)\n"
                "test_microvm.SUPERVISOR.end_with(int(sys.argv[1]), os.getppid())\n"
                "print('up', flush=True)\n"
                "time.sleep(20)\n")
        shell = "\"$@\" & wait"
        for which in ("launcher", "parent", "already gone"):
            with self.subTest(which):
                launcher = subprocess.Popen(["sleep", "20"])
                self.addCleanup(launcher.wait)
                self.addCleanup(launcher.kill)
                if which == "already gone":
                    launcher.kill()
                    launcher.wait()
                parent = subprocess.Popen(["sh", "-c", shell, "sh", sys.executable, "-c", code, str(launcher.pid)],
                                          stdout=subprocess.PIPE, text=True)
                self.addCleanup(parent.stdout.close)
                self.addCleanup(parent.wait)
                self.addCleanup(parent.kill)
                if which != "already gone":
                    self.assertEqual(parent.stdout.readline(), "up\n")
                    (launcher if which == "launcher" else parent).kill()
                started = time.monotonic()
                self.assertEqual(parent.stdout.readline(), "ended\n")
                self.assertLess(time.monotonic() - started, 5)

    def test_microvm_net_passes_lan_rules_and_lan_flag(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Local copy of sandbox-game alongside a stub microvm/sandbox-vm-supervisor.
            bindir = base / "repo"
            bindir.mkdir()
            (bindir / "microvm").mkdir()
            sg = bindir / "sandbox-game"
            src = SANDBOX_GAME.read_text()
            # Stub host-only hardware/device prereqs unavailable in the test container.
            for needle in (
                'if [ ! -c /dev/kvm ] || [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then',
                'if [ ! -r "/usr/lib/modules/$(uname -r)/vmlinuz" ]; then',
                'if [ ! -x /usr/libexec/virgl_render_server ]; then',
                'if [ ! -e "$VIRTIO_ICD" ]; then',
            ):
                self.assertIn(needle, src)
                src = src.replace(needle, 'if false; then', 1)
            sg.write_text(src)
            sg.chmod(0o755)
            for helper_name in ("sandbox-game-lib", "sandbox-landlock", "sandbox-seccomp"):
                (bindir / helper_name).symlink_to(repo_path(helper_name))
            args_out = base / "sup-args.json"
            sup = bindir / "microvm" / "sandbox-vm-supervisor"
            sup.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "with open(os.environ['OUT_ARGS'], 'w') as f:\n"
                "    json.dump([*sys.argv[1:], 'started-by', str(os.getppid())], f)\n"
            )
            sup.chmod(0o755)

            stubs = base / "stubs"
            stubs.mkdir()
            for tool in ("pasta", "passt", "ip", "bwrap", "fuse-overlayfs"):
                p = stubs / tool
                p.write_text("#!/bin/sh\nexit 0\n")
                p.chmod(0o755)

            gdir = base / "game"
            gdir.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(base / "home")
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_RUNTIME_DIR"] = str(base / "rt")
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
            env["OUT_ARGS"] = str(args_out)
            (base / "home").mkdir()
            (base / "rt").mkdir(mode=0o700)

            def run_case(extra_flags):
                if args_out.exists():
                    args_out.unlink()
                r = subprocess.run(
                    [str(sg), "--microvm", "--headless", "--name", "nettest", *extra_flags, str(gdir), "/bin/true"],
                    env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(r.returncode, 0, f"flags={extra_flags}\nstderr={r.stderr}")
                return json.loads(args_out.read_text())

            # Plain --net: empty LAN rules, no --net-lan.
            argv1 = run_case(["--net"])
            self.assertIn("--net", argv1)
            self.assertNotIn("--net-lan", argv1)
            self.assertEqual(argv1[argv1.index("--net-allow-lan") + 1], "[]")
            # Which process it is not to outlive.
            self.assertEqual(argv1[argv1.index("--parent-pid") + 1], argv1[argv1.index("started-by") + 1])

            # --net --allow-lan: passes JSON rules, still no --net-lan.
            argv2 = run_case(["--net", "--allow-lan", "192.168.1.5:443/tcp"])
            self.assertNotIn("--net-lan", argv2)
            self.assertEqual(
                json.loads(argv2[argv2.index("--net-allow-lan") + 1]),
                [["192.168.1.5/32", "tcp", "443"]],
            )

            # --net --lan: appends --net-lan.
            argv3 = run_case(["--net", "--lan"])
            self.assertIn("--net-lan", argv3)

            # --hdr forwards DXVK_HDR=1 via VIDEO_ENV.
            argv4 = run_case(["--hdr"])
            env_vals = [argv4[i + 1] for i in range(len(argv4) - 1) if argv4[i] == "--env"]
            self.assertIn("DXVK_HDR=1", env_vals)

            # Paths with ':' arrive whole, a file's and a folder's, on both sides.
            colon_file = base / "a: b.ini"
            colon_file.write_text("x=1\n")
            colon_dir = base / "Title: Sub"
            colon_dir.mkdir()
            argv5 = run_case(["--ro", str(colon_file), "/etc/a: b.ini",
                              "--ro", str(colon_dir), "/opt/Title: Sub"])
            at = argv5.index("--bind-file-ro")
            self.assertEqual(argv5[at + 1:at + 3], [str(colon_file), "/etc/a: b.ini"])
            at = argv5.index(str(colon_dir))
            self.assertEqual(argv5[at - 2], "--share-ro")
            self.assertEqual(argv5[at + 1], "/opt/Title: Sub")

    def test_microvm_taskbar_matching_for_gamescope_and_wayland(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bindir = base / "repo"
            bindir.mkdir()
            (bindir / "microvm").mkdir()
            sg = bindir / "sandbox-game"
            src = SANDBOX_GAME.read_text()
            for needle in (
                'if [ ! -c /dev/kvm ] || [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then',
                'if [ ! -r "/usr/lib/modules/$(uname -r)/vmlinuz" ]; then',
                'if [ ! -x /usr/libexec/virgl_render_server ]; then',
                'if [ ! -e "$VIRTIO_ICD" ]; then',
            ):
                self.assertIn(needle, src)
                src = src.replace(needle, 'if false; then', 1)
            sg.write_text(src)
            sg.chmod(0o755)
            for helper_name in ("sandbox-game-lib", "sandbox-landlock", "sandbox-seccomp"):
                (bindir / helper_name).symlink_to(repo_path(helper_name))

            args_out = base / "sup-args.json"
            sup = bindir / "microvm" / "sandbox-vm-supervisor"
            sup.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "with open(os.environ['OUT_ARGS'], 'w') as f:\n"
                "    json.dump(sys.argv[1:], f)\n"
            )
            sup.chmod(0o755)

            gs_out = base / "gs-env.json"
            stubs = base / "stubs"
            stubs.mkdir()
            for tool in ("pasta", "passt", "ip", "bwrap", "fuse-overlayfs"):
                p = stubs / tool
                p.write_text("#!/bin/sh\nexit 0\n")
                p.chmod(0o755)
            gs = stubs / "gamescope"
            gs.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "with open(os.environ['GS_OUT'], 'w') as f:\n"
                "    json.dump({'argv': sys.argv[1:], 'LD_PRELOAD': os.environ.get('LD_PRELOAD'), "
                "'SANDBOX_GAMESCOPE_APP_ID': os.environ.get('SANDBOX_GAMESCOPE_APP_ID')}, f)\n"
            )
            gs.chmod(0o755)

            gdir = base / "game"
            gdir.mkdir()
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            wl_sock = socket.socket(socket.AF_UNIX)
            wl_sock.bind(str(rt / "wayland-0"))
            self.addCleanup(wl_sock.close)

            home = base / "home"
            home.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_RUNTIME_DIR"] = str(rt)
            env["WAYLAND_DISPLAY"] = "wayland-0"
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
            env["OUT_ARGS"] = str(args_out)
            env["GS_OUT"] = str(gs_out)
            env.pop("SANDBOX_DISPLAY_RELAY", None)

            # 1. --microvm --wayland without security context passes --wayland-app-id.
            r1 = subprocess.run(
                [str(sg), "--microvm", "--wayland", "--name", "MvmWl", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            argv1 = json.loads(args_out.read_text())
            self.assertEqual(argv1[argv1.index("--wayland-app-id") + 1], "sandbox-game-MvmWl")

            # 2. SANDBOX_DISPLAY_RELAY=0 disables --wayland-app-id.
            args_out.unlink()
            r2 = subprocess.run(
                [str(sg), "--microvm", "--wayland", "--name", "MvmWl",
                 "--env", "SANDBOX_DISPLAY_RELAY=0", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertNotIn("--wayland-app-id", json.loads(args_out.read_text()))

            # An ID or class chosen by hand does the same, except that Wine
            # does not go by SDL's.
            for choice in ("SANDBOX_DISPLAY_RELAY=keep-class", "SDL_APP_ID=custom",
                           "SDL_VIDEO_WAYLAND_WMCLASS=custom"):
                with self.subTest(choice=choice):
                    args_out.unlink()
                    result = subprocess.run(
                        [str(sg), "--microvm", "--wayland", "--name", "MvmWl",
                         "--env", choice, str(gdir), "/bin/true"],
                        env=env, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("--wayland-app-id", json.loads(args_out.read_text()))

            # 3. --microvm (gamescope) preloads gamescope-app-id.so when present.
            helper = home / ".local/lib/sandbox-game/gamescope-app-id.so"
            helper.parent.mkdir(parents=True, exist_ok=True)
            helper.touch()
            r3 = subprocess.run(
                [str(sg), "--microvm", "--name", "MvmGs", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            gs_data = json.loads(gs_out.read_text())
            self.assertEqual(gs_data["LD_PRELOAD"], str(helper))
            self.assertEqual(gs_data["SANDBOX_GAMESCOPE_APP_ID"], "sandbox-game-MvmGs")

            # ld.so would take a path with a space or colon for several.
            for folder in ("ho me", "ho:me", "ho$me"):
                with self.subTest(folder=folder):
                    other = base / folder / ".local/lib/sandbox-game/gamescope-app-id.so"
                    other.parent.mkdir(parents=True)
                    other.touch()
                    gs_out.unlink()
                    result = subprocess.run(
                        [str(sg), "--microvm", "--name", "MvmGs", str(gdir), "/bin/true"],
                        env={**env, "HOME": str(base / folder)}, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIsNone(json.loads(gs_out.read_text())["LD_PRELOAD"])

            # Without the helper, gamescope still runs with no LD_PRELOAD.
            helper.unlink()
            gs_out.unlink()
            r4 = subprocess.run(
                [str(sg), "--microvm", "--name", "MvmGs", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r4.returncode, 0, r4.stderr)
            gs_data2 = json.loads(gs_out.read_text())
            self.assertIsNone(gs_data2["LD_PRELOAD"])
            self.assertIsNone(gs_data2["SANDBOX_GAMESCOPE_APP_ID"])

    def test_microvm_ro_bind_rejects_symlinks_in_game_and_compat(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bindir = base / "repo"
            bindir.mkdir()
            (bindir / "microvm").mkdir()
            sg = bindir / "sandbox-game"
            src = SANDBOX_GAME.read_text()
            for needle in (
                'if [ ! -c /dev/kvm ] || [ ! -r /dev/kvm ] || [ ! -w /dev/kvm ]; then',
                'if [ ! -r "/usr/lib/modules/$(uname -r)/vmlinuz" ]; then',
                'if [ ! -x /usr/libexec/virgl_render_server ]; then',
                'if [ ! -e "$VIRTIO_ICD" ]; then',
            ):
                src = src.replace(needle, 'if false; then', 1)
            sg.write_text(src)
            sg.chmod(0o755)
            for helper_name in ("sandbox-game-lib", "sandbox-landlock", "sandbox-seccomp"):
                (bindir / helper_name).symlink_to(repo_path(helper_name))
            sup = bindir / "microvm" / "sandbox-vm-supervisor"
            sup.write_text("#!/bin/sh\nexit 0\n")
            sup.chmod(0o755)
            stubs = base / "stubs"
            stubs.mkdir()
            for tool in ("bwrap", "fuse-overlayfs"):
                p = stubs / tool
                p.write_text("#!/bin/sh\nexit 0\n")
                p.chmod(0o755)

            gdir = base / "game"
            gdir.mkdir()
            ro_src = base / "moddir"
            ro_src.mkdir()
            home = base / "home"
            cap1 = home / "game-sandboxes" / "symgame"
            (cap1 / "overlay" / "rw").mkdir(parents=True)
            (cap1 / "overlay" / "rw" / "escape").symlink_to("/tmp")
            cap2 = home / "game-sandboxes" / "symcompat"
            (cap2 / "compat").mkdir(parents=True)
            (cap2 / "compat" / "escape").symlink_to("/tmp")
            (base / "rt").mkdir(mode=0o700)

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_RUNTIME_DIR"] = str(base / "rt")
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"

            r_game = subprocess.run(
                [str(sg), "--microvm", "--headless", "--name", "symgame",
                 "--ro", str(ro_src), "/game/escape/sub", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r_game.returncode, 0)
            self.assertIn("symbolic link is on the way there in /game", r_game.stderr)

            r_compat = subprocess.run(
                [str(sg), "--microvm", "--headless", "--name", "symcompat",
                 "--ro", str(ro_src), "/compat/escape/sub", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r_compat.returncode, 0)
            self.assertIn("symbolic link is on the way there in /compat", r_compat.stderr)

    def test_delete_and_bwrap_unmount_stale_fuse_merged(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            bindir = base / "repo"
            bindir.mkdir()
            mi_file = base / "fake-mountinfo"
            sg = bindir / "sandbox-game"
            src = SANDBOX_GAME.read_text()
            self.assertIn('"/proc/self/mountinfo"', src)
            src = src.replace('"/proc/self/mountinfo"', f'"{mi_file}"', 1)
            sg.write_text(src)
            sg.chmod(0o755)
            for helper_name in ("sandbox-game-lib", "sandbox-landlock", "sandbox-seccomp", "sandbox-uid"):
                (bindir / helper_name).symlink_to(repo_path(helper_name))

            log_file = base / "fusermount.log"
            stubs = base / "stubs"
            stubs.mkdir()
            fm = stubs / "fusermount3"
            fm.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "with open(os.environ['FM_LOG'], 'a') as f:\n"
                "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "if os.environ.get('FM_FAIL') == '1':\n"
                "    sys.exit(1)\n"
                "open(os.environ['FAKE_MI'], 'w').write('')\n"
            )
            fm.chmod(0o755)
            bwrap_stub = stubs / "bwrap"
            bwrap_stub.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = --help ]; then echo '  --overlay'; exit 0; fi\n"
                "exit 0\n"
            )
            bwrap_stub.chmod(0o755)

            home = base / "home"
            cap = home / "game-sandboxes" / "stalecap"
            (cap / "merged").mkdir(parents=True)
            (cap / "overlay" / "rw").mkdir(parents=True)
            (cap / "overlay" / "work").mkdir(parents=True)
            (cap / "home").mkdir(parents=True)
            (cap / ".overlay-fuse").write_text("")
            (base / "rt").mkdir(mode=0o700)
            gdir = base / "game"
            gdir.mkdir()

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_RUNTIME_DIR"] = str(base / "rt")
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
            env["FM_LOG"] = str(log_file)
            env["FAKE_MI"] = str(mi_file)

            mp = str((cap / "merged").resolve())
            mi_line = f"123 100 0:99 / {mp} rw,nosuid,nodev - fuse.fuse-overlayfs fuse-overlayfs rw\n"

            # 1. If fusermount3 fails to unmount, --delete must refuse and leave $CAP intact.
            mi_file.write_text(mi_line)
            e_fail = env.copy()
            e_fail["FM_FAIL"] = "1"
            r_fail = subprocess.run(
                [str(sg), "--delete", "stalecap"],
                input="y\n", env=e_fail, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(r_fail.returncode, 0)
            self.assertIn("cannot unmount stale overlay", r_fail.stderr)
            self.assertTrue(cap.exists())

            # 2. Switching back to bwrap (--overlay) unmounts stale $CAP/merged before adopt-overlay.
            log_file.write_text("")
            mi_file.write_text(mi_line)
            r_bwrap = subprocess.run(
                [str(sg), "--headless", "--name", "stalecap", str(gdir), "/bin/true"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_bwrap.returncode, 0, r_bwrap.stderr)
            self.assertIn(f"-u -- {mp}", log_file.read_text())
            self.assertFalse((cap / ".overlay-fuse").exists())

            # 3. Broken (ENOTCONN-like) mountpoint where stat($CAP/merged) fails
            #    must still be detected from mountinfo and unmounted by --delete.
            (cap / "merged").rmdir()
            log_file.write_text("")
            mi_file.write_text(mi_line)
            r_del = subprocess.run(
                [str(sg), "--delete", "stalecap"],
                input="y\n", env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_del.returncode, 0, r_del.stderr)
            self.assertIn(f"-u -- {mp}", log_file.read_text())
            self.assertFalse(cap.exists())


class GuestInitAndVmmCTests(unittest.TestCase):
    def test_sandbox_vm_init_nofollow_and_read_file_exact(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            harness = base / "harness.c"
            init_c = ROOT / "microvm" / "sandbox-vm-init.c"
            harness.write_text(f'''
#include <stdio.h>
#include <stdlib.h>
#include <assert.h>
#define _start init_unused_start
#include "{init_c}"
#undef _start
int main(int argc, char **argv) {{
    (void)argc;
    const char *root = argv[1];
    assert(ensure_target_nofollow(root, "/game/ok/sub", 0) == 0);
    assert(ensure_target_nofollow(root, "/game/link/sub", 0) < 0);
    assert(ensure_target_nofollow(root, "/game/ok/file.ini", 1) == 0);
    assert(ensure_target_nofollow(root, "/game/ok/file.ini", 1) == 0);
    assert(ensure_target_nofollow(root, "/game/ok/sub", 1) == -EISDIR);
    assert(ensure_target_nofollow(root, "/game/linkfile", 1) < 0);
    assert(ensure_target_nofollow(root, "/game/fifo", 1) == 0);
    assert(ensure_target_nofollow(root, "/game/../escape", 0) == -EINVAL);

    char small[8];
    assert(read_file_exact(argv[2], small, sizeof(small)) == -EOVERFLOW);
    assert(read_file_exact(argv[3], small, sizeof(small)) == 5);
    return 0;
}}
''')
            root = base / "newroot"
            (root / "game").mkdir(parents=True)
            (root / "game" / "link").symlink_to("/tmp")
            (root / "game" / "linkfile").symlink_to("/etc/hosts")
            os.mkfifo(root / "game" / "fifo")
            big_f = base / "big"
            big_f.write_bytes(b"0123456789")
            small_f = base / "small"
            small_f.write_bytes(b"hello")

            exe = base / "harness"
            cc = subprocess.run(
                ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
                 "-o", str(exe), str(harness)],
                capture_output=True, text=True,
            )
            self.assertEqual(cc.returncode, 0, cc.stderr)
            run = subprocess.run([str(exe), str(root), str(big_f), str(small_f)],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_sandbox_vm_cli_rejects_whitespace_and_shm_overflow(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            inc = base / "inc"
            inc.mkdir()
            (inc / "libkrun.h").write_text('''
#include <stdint.h>
#include <stdbool.h>
#define KRUN_FS_ROOT_TAG "/dev/root"
#define KRUN_KERNEL_FORMAT_IMAGE_GZ 2
#define VIRGLRENDERER_VENUS (1U << 0)
#define VIRGLRENDERER_NO_VIRGL (1U << 1)
#define VIRGLRENDERER_RENDER_SERVER (1U << 2)
#define VIRGLRENDERER_USE_EXTERNAL_BLOB (1U << 3)
#define VIRGLRENDERER_USE_ASYNC_FENCE_CB (1U << 4)
#define VIRGLRENDERER_THREAD_SYNC (1U << 5)
#define COMPAT_NET_FEATURES 0
static inline int32_t krun_set_log_level(uint32_t l) { (void)l; return 0; }
static inline int32_t krun_create_ctx(void) { return 0; }
static inline int32_t krun_set_vm_config(uint32_t c, uint8_t v, uint32_t r) { (void)c;(void)v;(void)r; return 0; }
static inline int32_t krun_disable_implicit_console(uint32_t c) { (void)c; return 0; }
static inline int32_t krun_add_serial_console_default(uint32_t c, int a, int b) { (void)c;(void)a;(void)b; return 0; }
static inline int32_t krun_add_virtiofs3(uint32_t c, const char *t, const char *p, uint64_t s, bool r) { (void)c;(void)t;(void)p;(void)s;(void)r; return 0; }
static inline int32_t krun_disable_implicit_vsock(uint32_t c) { (void)c; return 0; }
static inline int32_t krun_add_vsock(uint32_t c, uint32_t f) { (void)c;(void)f; return 0; }
static inline int32_t krun_add_vsock_port2(uint32_t c, uint32_t p, const char *s, bool l) { (void)c;(void)p;(void)s;(void)l; return 0; }
static inline int32_t krun_add_net_unixstream(uint32_t c, const char *p, int fd, uint8_t *m, uint32_t f, uint32_t fl) { (void)c;(void)p;(void)fd;(void)m;(void)f;(void)fl; return 0; }
static inline int32_t krun_set_gpu_options2(uint32_t c, uint32_t f, uint64_t s) { (void)c;(void)f;(void)s; return 0; }
static inline int32_t krun_set_gpu_render_server_fd(uint32_t c, int fd) { (void)c;(void)fd; return 0; }
static inline int32_t krun_set_kernel(uint32_t c, const char *k, uint32_t f, const char *i, const char *cl) { (void)c;(void)k;(void)f;(void)i;(void)cl; return 0; }
static inline int32_t krun_start_enter(uint32_t c) { (void)c; return 0; }
''')
            exe = base / "sandbox-vm-test"
            cc = subprocess.run(
                ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{inc}",
                 "-o", str(exe), str(ROOT / "microvm" / "sandbox-vm.c")],
                capture_output=True, text=True,
            )
            self.assertEqual(cc.returncode, 0, cc.stderr)

            r1 = subprocess.run([str(exe), "--vcpus", " -1"], capture_output=True, text=True)
            self.assertEqual(r1.returncode, 2)
            self.assertIn("invalid --vcpus", r1.stderr)

            r2 = subprocess.run([str(exe), "--gpu-shm-mib", str(1 << 44)], capture_output=True, text=True)
            self.assertEqual(r2.returncode, 2)
            self.assertIn("--gpu-shm-mib must be", r2.stderr)

    def test_install_sh_rebuilds_updated_microvm_sources(self):
        import shutil as _sh
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = base / "repo"
            _sh.copytree(ROOT, src, ignore=_sh.ignore_patterns(".git", "__pycache__", "handoff"))
            # Plant older pre-existing compiled binaries with stale content & old mtime.
            init_bin = src / "microvm" / "sandbox-vm-init"
            probe_bin = src / "microvm" / "sandbox-vm-gpu-probe"
            for b in (init_bin, probe_bin):
                b.write_bytes(b"STALE_BINARY")
                b.chmod(0o755)
                os.utime(b, (1_000_000_000, 1_000_000_000))

            home = base / "home"
            home.mkdir()
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["XDG_CONFIG_HOME"] = str(base / "cfg")
            env["XDG_DATA_HOME"] = str(base / "data")
            env["XDG_RUNTIME_DIR"] = str(base / "rt")
            (base / "rt").mkdir(mode=0o700)

            r = subprocess.run([str(src / "install.sh")], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            installed_init = home / ".local" / "lib" / "sandbox-game" / "microvm" / "sandbox-vm-init"
            installed_probe = home / ".local" / "lib" / "sandbox-game" / "microvm" / "sandbox-vm-gpu-probe"
            self.assertTrue(installed_init.is_file())
            self.assertTrue(installed_probe.is_file())
            self.assertTrue(installed_init.read_bytes().startswith(b"\x7fELF"))
            self.assertTrue(installed_probe.read_bytes().startswith(b"\x7fELF"))

    def test_fuse_mountpoint_detection_and_unmount_fallback(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            mp = base / "my game" / "merged"
            mp.parent.mkdir(parents=True)
            mp.mkdir()
            mi = base / "mountinfo"
            escaped = str(mp).replace(" ", "\\040")
            mi.write_text(
                f"123 100 0:99 / {escaped} rw,nosuid,nodev - fuse.fuse-overlayfs fuse-overlayfs rw\n"
            )
            self.assertTrue(SUPERVISOR.is_mountpoint(mp, mountinfo_path=str(mi)))
            self.assertFalse(SUPERVISOR.is_mountpoint(base / "other", mountinfo_path=str(mi)))

            # Verify retries + lazy -uz fallback when -u keeps failing.
            calls = []
            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return mock.Mock(returncode=1 if "-u" in cmd else 0)

            with mock.patch.object(SUPERVISOR, "is_mountpoint", return_value=True), \
                 mock.patch.object(SUPERVISOR.shutil, "which", return_value="/usr/bin/fusermount3"), \
                 mock.patch.object(SUPERVISOR.subprocess, "run", side_effect=fake_run):
                SUPERVISOR.unmount_fuse_overlay(mp, retries=2, delay=0.0)
            self.assertEqual(calls, [
                ["/usr/bin/fusermount3", "-u", str(mp)],
                ["/usr/bin/fusermount3", "-u", str(mp)],
                ["/usr/bin/fusermount3", "-uz", str(mp)],
            ])


if __name__ == "__main__":
    unittest.main()
