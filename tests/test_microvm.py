#!/usr/bin/env python3
"""Unit tests for microvm/ initramfs caching, control bridge, and helpers."""
import array
from concurrent.futures import ThreadPoolExecutor
import gzip
import importlib.util
from importlib.machinery import SourceFileLoader
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INITRAMFS_BIN = ROOT / "microvm" / "sandbox-vm-initramfs"
SUPERVISOR_BIN = ROOT / "microvm" / "sandbox-vm-supervisor"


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

        v2r, r2v, fds_fwd, closed = bridge.stats()
        self.assertEqual((v2r, r2v, fds_fwd, closed), (1, 1, 1, False))


if __name__ == "__main__":
    unittest.main()
