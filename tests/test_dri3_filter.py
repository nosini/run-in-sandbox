"""virtual-gpu/xwayland-dri3-filter: how it reads X11 requests, what it lets
through, and the script end to end around a stand-in Xwayland. No X server or
GPU: the stand-in speaks just enough X11, and hands out a descriptor of
/dev/null where a real one would hand out its render node."""
import array
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import random
import resource
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths  # noqa: E402,F401  (takes the user's settings out of the environment)

ROOT = Path(__file__).resolve().parents[1]
FILTER = ROOT / "virtual-gpu/xwayland-dri3-filter"
DRI3, BIG = 149, 133
OPEN = struct.pack("=BBHII", DRI3, 1, 3, 0x123, 0)
REFUSED = struct.pack("=BBHII", DRI3, 0xFF, 3, 0x123, 0)
BIG_ENABLE = struct.pack("=BBH", BIG, 0, 1)


def _load():
    loader = importlib.machinery.SourceFileLoader("xwayland_dri3_filter", str(FILTER))
    spec = importlib.util.spec_from_loader("xwayland_dri3_filter", loader)
    module = importlib.util.module_from_spec(spec)
    dont_write, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = dont_write
    return module


dri3 = _load()


def setup(name=b"", auth=b""):
    def pad(data):
        return data + b"\0" * (-len(data) % 4)
    return struct.pack("=cxHHHHxx", dri3.NATIVE_ORDER, 11, 0, len(name), len(auth)) \
        + pad(name) + pad(auth)


class RequestsTest(unittest.TestCase):
    def requests(self, started=True):
        requests = dri3.Requests(DRI3, BIG)
        if started:
            self.assertEqual(requests.filter(setup()), setup())
        return requests

    def test_only_dri3_open_is_changed(self):
        other = b"".join(struct.pack("=BBHII", DRI3, minor, 3, 1, 2)
                         for minor in range(256) if minor != 1)
        elsewhere = struct.pack("=BBHII", DRI3 + 1, 1, 3, 1, 2)
        # The same bytes as the data of another request are not a request.
        data = struct.pack("=BBH", 127, 0, 1 + 2 * len(OPEN) // 4) + OPEN * 2
        self.assertEqual(self.requests().filter(other + OPEN + elsewhere + data + OPEN),
                         other + REFUSED + elsewhere + data + REFUSED)

    def test_every_split_of_the_stream_reads_the_same(self):
        name, auth = b"MIT-MAGIC-COOKIE-1", b"0123456789abcdef"
        stream = [setup(name, auth), OPEN, BIG_ENABLE,
                  struct.pack("=BBHIII", DRI3, 1, 0, 4, 0x123, 0),
                  struct.pack("=BBHI", 127, 0, 0, 5) + OPEN, OPEN]
        wanted = [stream[0], REFUSED, BIG_ENABLE,
                  struct.pack("=BBHIII", DRI3, 0xFF, 0, 4, 0x123, 0), stream[4], REFUSED]
        stream, wanted = b"".join(stream), b"".join(wanted)
        splits = [[i] for i in range(1, len(stream))] + [list(range(1, len(stream)))]
        rng = random.Random(1)
        splits += [sorted(rng.sample(range(1, len(stream)), 6)) for _ in range(200)]
        for cuts in splits:
            requests = self.requests(started=False)
            parts = [stream[a:b] for a, b in zip([0, *cuts], [*cuts, len(stream)])]
            passed = b""
            for part in parts:
                passed += requests.filter(part)
                # Never the start of a header the filter has not read whole.
                self.assertEqual(passed, wanted[:len(passed)], cuts)
            self.assertEqual(passed, wanted, cuts)

    def test_streams_it_could_misread_are_refused(self):
        no_length = struct.pack("=BBHI", 127, 0, 0, 5)
        wrong_order = b"B" if dri3.NATIVE_ORDER == b"l" else b"l"
        # Turned on only by a request the server takes as such.
        for before in (b"", struct.pack("=BBHI", BIG, 0, 2, 0), struct.pack("=BBH", BIG, 1, 1)):
            with self.assertRaises(dri3.Refused):
                self.requests().filter(before + no_length)
        for length in (0, 1, dri3.MAX_REQUEST + 1, 0xFFFFFFFF):
            with self.assertRaises(dri3.Refused):
                self.requests().filter(BIG_ENABLE + struct.pack("=BBHI", 127, 0, 0, length))
        with self.assertRaises(dri3.Refused):
            self.requests(started=False).filter(wrong_order + setup()[1:])

    def test_without_the_extensions_nothing_is_changed(self):
        requests = dri3.Requests(None, None)
        self.assertEqual(requests.filter(setup() + OPEN), setup() + OPEN)

    def test_only_descriptors_of_buffers_and_shared_memory_pass(self):
        memfd = os.memfd_create("buffer")
        # An eventfd and a pidfd have no file type, as a dma-buf; the files are
        # plain ones, as shared memory. /dev is a tmpfs, which memfds are on.
        others = {"eventfd": os.eventfd(0), "pidfd": os.pidfd_open(os.getpid())}
        for path in ("/dev/null", "/dev", "/", "/proc/self/maps"):
            others[path] = os.open(path, os.O_RDONLY)
        pair = socket.socketpair()
        self.addCleanup(lambda: ([os.close(fd) for fd in (memfd, *others.values())],
                                 [sock.close() for sock in pair]))
        others["socket"] = os.dup(pair[0].fileno())
        dri3.check_descriptors([memfd])
        for name, fd in others.items():
            with self.subTest(name), self.assertRaises(dri3.Refused):
                dri3.check_descriptors([memfd, fd])
        # Not the file system alone: a device node can be on one that passes.
        for magic in (dri3.TMPFS_MAGIC, dri3.DMA_BUF_MAGIC):
            with mock.patch.object(dri3, "filesystem", return_value=magic), \
                    self.assertRaises(dri3.Refused):
                dri3.check_descriptors([others["/dev/null"]])

    def test_dma_bufs_pass(self):
        try:
            device = os.open("/dev/udmabuf", os.O_RDWR | os.O_CLOEXEC)
        except OSError as e:
            self.skipTest(f"/dev/udmabuf: {e.strerror}")
        self.addCleanup(os.close, device)
        memfd = os.memfd_create("buffer", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        self.addCleanup(os.close, memfd)
        size = resource.getpagesize()
        os.ftruncate(memfd, size)
        fcntl.fcntl(memfd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK)
        udmabuf_create = 0x40187542
        buffer = fcntl.ioctl(device, udmabuf_create,
                             bytearray(struct.pack("=IIQQ", memfd, 1, 0, size)))
        self.addCleanup(os.close, buffer)
        dri3.check_descriptors([buffer])

    def test_arguments(self):
        self.assertEqual(
            dri3.parse([":3", "-rootless", "-core", "-terminate", "10", "-listenfd", "30",
                        "-listen", "31", "-displayfd", "33", "-wm", "34", "-shm"]),
            ([":3", "-rootless", "-core", "-terminate", "10", "-displayfd", "33", "-wm", "34"],
             [30, 31], 3))
        self.assertEqual(dri3.parse([":0", "-nolisten", "tcp", "-wm", "7"]),
                         ([":0", "-wm", "7"], [], 0))
        # Anything else to listen on would go around the filter.
        for args in (["-listen", "tcp"], ["-initfd", "5"], ["-listenfd"]):
            with self.assertRaises(SystemExit):
                dri3.parse([":0", *args])


class FilterTest(unittest.TestCase):
    def test_a_link_that_fails_half_way_leaves_nothing_behind(self):
        owner = dri3.Filter([], None, None)
        self.addCleanup(owner.sel.close)
        ends = [*socket.socketpair(), *socket.socketpair()]
        for sock in ends:
            self.addCleanup(sock.close)
        register, seen = owner.sel.register, []

        def second_fails(*args):
            seen.append(args)
            if len(seen) == 2:
                raise OSError(dri3.errno.ENOSPC, "no more watches")
            return register(*args)

        with mock.patch.object(owner.sel, "register", second_fails), \
                self.assertRaises(OSError):
            dri3.Link(owner, ends[0], ends[2])
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(owner.sel.get_map()), 0)
        self.assertEqual((ends[0].fileno(), ends[2].fileno()), (-1, -1))
        self.assertFalse(owner.accepting)

    def test_a_server_that_takes_no_clients_holds_nobody_up(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as server:
            server.bind(folder + "/server")
            server.listen(0)
            target = os.open(folder + "/server", os.O_PATH)
            self.addCleanup(os.close, target)
            owner = dri3.Filter([], target, None)
            self.addCleanup(owner.sel.close)
            waiting = []
            self.addCleanup(lambda: [sock.close() for sock in waiting])
            started = time.monotonic()
            with self.assertRaises(BlockingIOError):
                for _ in range(10):
                    waiting.append(owner.connect(0))
            self.assertTrue(waiting)
            self.assertLess(time.monotonic() - started, 5)


# Takes the filter's own socket from its arguments. Every client gets setup,
# QueryExtension, NoOperation, GetInputFocus and DRI3; anything else, or a
# request number DRI3 does not have, gets BadRequest. DRI3Open and NoOperation
# with data 1 answer with a descriptor: /dev/null, a character device. With
# -terminate it ends when its last client leaves, as Xwayland does. An event
# longer than 32 bytes comes before each answer to QueryExtension.
XWAYLAND = r'''
import array, json, os, socket, struct, sys, threading
base = os.environ["TEST_BASE"]
listeners = [int(sys.argv[i + 1]) for i, a in enumerate(sys.argv) if a == "-listenfd"]
json.dump({"args": sys.argv[1:], "pid": os.getpid()}, open(base + "/started.new", "w"))
os.rename(base + "/started.new", base + "/started")
clients = 0
def serve(sock):
    global clients
    clients += 1
    try:
        talk(sock)
    finally:
        clients -= 1
        if not clients and "-terminate" in sys.argv:
            os._exit(0)
def talk(sock):
    stream = sock.makefile("rb")
    n, d = struct.unpack("=HH", stream.read(12)[6:10])
    stream.read((n + 3 & ~3) + (d + 3 & ~3))
    sock.sendall(struct.pack("=BxHHH", 1, 11, 0, 2) + bytes(8))
    seq = 0
    while True:
        head = stream.read(4)
        if len(head) < 4:
            return
        seq += 1
        major, minor, length = struct.unpack("=BBH", head)
        body = stream.read(length * 4 - 4)
        answer = struct.pack("=BBHI24x", 1, 1, seq, 0)
        if major == 98:
            name = body[4:4 + struct.unpack("=H", body[:2])[0]]
            code = {b"DRI3": 149, b"BIG-REQUESTS": 133}[name]
            sock.sendall(struct.pack("=BxHI24x", 35, seq, 2) + b"\1" * 8)
            sock.sendall(struct.pack("=BxHIBB22x", 1, seq, 0, 1, code))
        elif (major, minor) in ((149, 1), (127, 1)):
            fd = os.open("/dev/null", os.O_RDWR)
            sock.sendmsg([answer], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])
            os.close(fd)
        elif major == 43:
            sock.sendall(answer)
        else:
            sock.sendall(struct.pack("=BBHIHB21x", 0, 1, seq, 0, minor, major))
listener = socket.socket(fileno=listeners[0])
while True:
    threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()
'''


class ProcessTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        real = self.base / "xwayland"
        real.write_text("#!/usr/bin/python3 -I" + XWAYLAND)
        real.chmod(0o755)
        (self.base / "private").mkdir()
        # The paths it has in the sandbox, moved to this test's folder.
        source = FILTER.read_text()
        for name, value in (("REAL", real), ("PRIVATE_DIR", self.base / "private")):
            line = next(l for l in source.splitlines() if l.startswith(f"{name} = "))
            source = source.replace(line, f"{name} = {str(value)!r}", 1)
        self.script = self.base / "filter"
        self.script.write_text(source)
        self.log = open(self.base / "log", "w+")
        self.addCleanup(self.log.close)

    def start(self, *args, limits=None):
        display = socket.socket(socket.AF_UNIX)
        display.bind(str(self.base / "display"))
        display.listen(8)
        os.set_inheritable(display.fileno(), True)
        self.process = subprocess.Popen(
            [sys.executable, "-I", str(self.script), ":7", "-rootless",
             "-listenfd", str(display.fileno()), *args],
            pass_fds=[display.fileno()], stderr=self.log, stdin=subprocess.DEVNULL,
            env={"TEST_BASE": str(self.base), "PATH": "/usr/bin:/bin"},
            preexec_fn=limits and (lambda: resource.setrlimit(resource.RLIMIT_NOFILE, limits)))
        display.close()
        self.addCleanup(self.process.wait)
        self.addCleanup(self.process.kill)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(10)
        sock.connect(str(self.base / "display"))
        sock.sendall(setup())
        self.assertEqual(self.read(sock, 16)[0][0], 1)
        return sock

    def read(self, sock, size):
        data, fds = b"", array.array("i")
        while len(data) < size:
            part, anc, _, _ = sock.recvmsg(size - len(data), 256)
            for _, _, raw in anc:
                fds.frombytes(raw)
            if not part:
                break
            data += part
        for fd in fds:
            os.close(fd)
        return data, len(fds)

    def test_clients_get_no_device_and_cannot_go_around(self):
        self.start()
        sock = self.connect()
        sock.sendall(OPEN + struct.pack("=BBH", 43, 0, 1))
        error, fds = self.read(sock, 32)
        self.assertEqual((error[0], error[1], struct.unpack("=H", error[2:4])[0], fds), (0, 1, 1, 0))
        answer, _ = self.read(sock, 32)
        self.assertEqual((answer[0], struct.unpack("=H", answer[2:4])[0]), (1, 2))

        # A device that comes unasked, as if the requests had been misread,
        # ends that connection and no other.
        other = self.connect()
        sock.sendall(struct.pack("=BBH", 127, 1, 1))
        self.assertEqual(self.read(sock, 32), (b"", 0))
        other.sendall(struct.pack("=BBH", 43, 0, 1))
        self.assertEqual(self.read(other, 32)[0][0], 1)
        self.log.seek(0)
        self.assertIn("neither a buffer nor shared memory", self.log.read())

        # Xwayland is the process that was started, and listens on the
        # filter's socket alone.
        started = json.loads((self.base / "started").read_text())
        self.assertEqual(started["pid"], self.process.pid)
        self.assertEqual(started["args"][:3], [":7", "-rootless", "-listenfd"])
        self.assertEqual(len(started["args"]), 4)
        self.assertEqual(os.listdir(self.base / "private"), [])

    def test_its_own_connection_does_not_end_xwayland(self):
        # Gamescope passes -terminate and no -wm: the filter's connection is
        # then the first, and must not be the last before a client comes.
        self.start("-terminate")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.process.wait(1)
        sock = self.connect()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.process.wait(0.5)
        sock.sendall(struct.pack("=BBH", 43, 0, 1))
        self.assertEqual(self.read(sock, 32)[0][0], 1)
        # And it is gone by then: the client is the last.
        sock.close()
        self.assertEqual(self.process.wait(10), 0)

    def filter_pid(self):
        children = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children")
        return int(children.read_text().split()[0])

    def test_the_soft_limit_on_descriptors_does_not_limit_clients(self):
        # Two descriptors a client, so the soft limit would allow 16 or so.
        self.start(limits=(40, 4096))
        for _ in range(25):
            self.connect()
        # Xwayland keeps the limit it was given.
        self.assertEqual(resource.prlimit(self.process.pid, resource.RLIMIT_NOFILE), (40, 4096))
        self.assertEqual(resource.prlimit(self.filter_pid(), resource.RLIMIT_NOFILE), (4096, 4096))

    def test_out_of_descriptors_it_waits_and_goes_on(self):
        # Whether the client's or the server's descriptor is the one too many
        # depends on how many are open, so with an even and an odd limit.
        for limit in (40, 41):
            with self.subTest(limit=limit):
                self.start(limits=(limit, limit))
                clients = [self.connect()]
                pid = self.filter_pid()
                for _ in range(24):
                    sock = socket.socket(socket.AF_UNIX)
                    self.addCleanup(sock.close)
                    sock.setblocking(False)
                    try:
                        sock.connect(str(self.base / "display"))
                    except BlockingIOError:     # nobody takes them any more
                        break
                    clients.append(sock)
                    time.sleep(0.01)

                def used():
                    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
                    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

                before = used()
                time.sleep(1.5)
                self.assertLess(used() - before, 0.5)
                for sock in clients:
                    sock.close()
                self.connect()
                self.process.kill()
                self.process.wait()
                (self.base / "display").unlink()

    def test_filter_ends_with_xwayland(self):
        self.start()
        sock = self.connect()
        self.process.kill()
        self.process.wait()
        self.assertEqual(self.read(sock, 1), (b"", 0))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_UNIX) as again:
                try:
                    again.connect(str(self.base / "display"))
                except ConnectionRefusedError:
                    return
            time.sleep(0.02)
        self.fail("the filter outlived Xwayland")


if __name__ == "__main__":
    unittest.main()
