#!/usr/bin/env python3
"""Focused checks for sandbox-landlock's display and attach connections."""
import array
import errno
import importlib.util
import json
from importlib.machinery import SourceFileLoader
import os
import pty
import select
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path


def load_landlock():
    # A script without .py, so spelled out; no bytecode left next to it.
    loader = SourceFileLoader("sandbox_landlock", str(repo_path("sandbox-landlock")))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    sys.dont_write_bytecode, saved = True, sys.dont_write_bytecode
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


LANDLOCK = load_landlock()


class FakeSelector:
    def __init__(self):
        self.registered = {}

    def register(self, sock, events, data=None):
        self.registered[sock] = (events, data)

    def unregister(self, sock):
        self.registered.pop(sock, None)

    def modify(self, sock, events, data=None):
        self.registered[sock] = (events, data)


class FakeSocket:
    def __init__(self, recv_result=(b"", [], 0)):
        self.recv_result = recv_result
        self.sent = []
        self.closed = False
        self.blocking = True

    def connect(self, address):
        self.address = address

    def recvmsg(self, *_args, **_kwargs):
        return self.recv_result

    def sendmsg(self, buffers, anc=()):
        self.sent.append((buffers, anc))
        return sum(len(part) for part in buffers)

    def setblocking(self, flag):
        self.blocking = flag

    def close(self):
        self.closed = True


class FakeListener:
    def __init__(self, *clients):
        self.clients = list(clients)

    def accept(self):
        return self.clients.pop(0), None


class FakeOwner:
    def __init__(self):
        self.sel = FakeSelector()
        self.links = set()


def make_ondemand(pid=12345):
    ondemand = LANDLOCK.OnDemand.__new__(LANDLOCK.OnDemand)
    ondemand.sel = FakeSelector()
    ondemand.listener = None
    ondemand.command = ["true"]
    ondemand.pid = pid
    ondemand.pidfd = None
    ondemand.display = None
    ondemand.shown = False
    ondemand.served = False
    ondemand.closed_on = False
    ondemand.waiting = []
    ondemand.links = set()
    return ondemand


def read_closed(sock):
    try:
        return sock.recv(1024)
    except ConnectionResetError:
        return b""


def wait_for(path, timeout=5):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"{path} did not appear")
        time.sleep(0.01)


class TruncatedMessageTests(unittest.TestCase):
    def test_truncated_descriptors_close_the_link_without_forwarding(self):
        owner = FakeOwner()
        client, server = FakeSocket(), FakeSocket()
        link = LANDLOCK.Link(owner, client, server)
        owner.links.add(link)
        received = os.pipe()
        anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                array.array("i", received).tobytes())]
        client.recv_result = (b"request", anc, socket.MSG_CTRUNC, None)
        link.pump(client, LANDLOCK.selectors.EVENT_READ)
        self.assertTrue(link.closed)
        self.assertTrue(client.closed)
        self.assertTrue(server.closed)
        self.assertNotIn(link, owner.links)
        self.assertEqual(client.sent, [])
        self.assertEqual(server.sent, [])
        self.assertEqual(link.queue[server], [])
        for fd in received:
            with self.assertRaises(OSError):
                os.fstat(fd)


class LinkUpdateTests(unittest.TestCase):
    def test_a_selector_error_while_updating_closes_the_link(self):
        owner = FakeOwner()
        client, server = FakeSocket(), FakeSocket()
        server.sendmsg = mock.Mock(side_effect=BlockingIOError)
        link = LANDLOCK.Link(owner, client, server)
        owner.links.add(link)
        client.recv_result = (b"request", [], 0, None)
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(owner.sel, "modify", side_effect=error):
            link.pump(client, LANDLOCK.selectors.EVENT_READ)
        self.assertTrue(link.closed)
        self.assertTrue(client.closed)
        self.assertTrue(server.closed)
        self.assertNotIn(link, owner.links)


class OnDemandReopenTests(unittest.TestCase):
    def test_a_new_gamescope_session_clears_the_earlier_window_close(self):
        ondemand = make_ondemand(pid=None)
        ondemand.closed_on = True
        with mock.patch.object(LANDLOCK.os, "fork", return_value=12345), \
                mock.patch.object(LANDLOCK.os, "pidfd_open", return_value=4321):
            ondemand.start()
        self.assertFalse(ondemand.closed_on)

    def test_reopen_then_exit_1_is_not_masked_by_the_earlier_window(self):
        class Finished(Exception):
            def __init__(self, status):
                self.status = status

        def finished(status):
            raise Finished(status)

        ondemand = make_ondemand(pid=None)
        ondemand.closed_on = True
        with mock.patch.object(LANDLOCK.os, "fork", return_value=12345), \
                mock.patch.object(LANDLOCK.os, "pidfd_open", side_effect=[4321, 99]):
            ondemand.start()
        key = mock.Mock(data=None, fileobj=99)
        ondemand.sel.select = mock.Mock(return_value=[(key, LANDLOCK.selectors.EVENT_READ)])
        status = 1 << 8                 # the game exited with status 1
        with mock.patch.object(LANDLOCK.os, "pidfd_open", return_value=99), \
                mock.patch.object(LANDLOCK.os, "waitpid", return_value=(777, status)), \
                mock.patch.object(LANDLOCK.signal, "signal"), \
                mock.patch.object(LANDLOCK, "terminate"), \
                mock.patch.object(LANDLOCK, "finish", side_effect=finished) as finish:
            with self.assertRaises(Finished) as caught:
                ondemand.serve(777)
        self.assertEqual(caught.exception.status, status)
        finish.assert_called_once_with(status)


class OnDemandFloodTests(unittest.TestCase):
    def test_accept_closes_clients_beyond_the_waiting_cap(self):
        ondemand = make_ondemand()
        ondemand.connect = lambda: None
        ondemand.waiting = [FakeSocket() for _ in range(LANDLOCK.MAX_WAITING)]
        extra = FakeSocket()
        ondemand.listener = FakeListener(extra)
        ondemand.accept()
        self.assertTrue(extra.closed)
        self.assertEqual(len(ondemand.waiting), LANDLOCK.MAX_WAITING)
        self.assertTrue(all(not client.closed for client in ondemand.waiting))

    def test_accept_closes_clients_beyond_the_link_cap(self):
        ondemand = make_ondemand()
        ondemand.connect = lambda: None
        ondemand.links = {object() for _ in range(LANDLOCK.MAX_LINKS)}
        extra = FakeSocket()
        ondemand.listener = FakeListener(extra)
        ondemand.accept()
        self.assertTrue(extra.closed)
        self.assertEqual(ondemand.waiting, [])

    def test_a_flood_never_grows_waiting_past_the_cap(self):
        ondemand = make_ondemand()
        ondemand.connect = lambda: None
        clients = [FakeSocket() for _ in range(LANDLOCK.MAX_WAITING + 10)]
        ondemand.listener = FakeListener(*clients)
        for _ in clients:
            ondemand.accept()
        self.assertEqual(len(ondemand.waiting), LANDLOCK.MAX_WAITING)
        self.assertEqual(sum(client.closed for client in clients), 10)

    def test_connect_survives_emfile_creating_a_socket(self):
        ondemand = make_ondemand()
        client = FakeSocket()
        ondemand.waiting = [client]
        ondemand.display = 7
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(LANDLOCK.socket, "socket", side_effect=error):
            ondemand.connect()
        self.assertFalse(client.closed)
        self.assertEqual(ondemand.waiting, [client])
        self.assertEqual(ondemand.links, set())

    def test_connect_survives_emfile_finding_the_display(self):
        ondemand = make_ondemand()
        client = FakeSocket()
        ondemand.waiting = [client]
        ondemand.display = None
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(LANDLOCK.os, "listdir", side_effect=error):
            ondemand.connect()
        self.assertIsNone(ondemand.display)
        self.assertFalse(ondemand.shown)
        self.assertFalse(client.closed)
        self.assertEqual(ondemand.waiting, [client])
        self.assertEqual(ondemand.links, set())

    def test_connect_survives_emfile_registering_a_link(self):
        ondemand = make_ondemand()
        client = FakeSocket()
        ondemand.waiting = [client]
        ondemand.display = 7
        server = FakeSocket()
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(LANDLOCK.socket, "socket", return_value=server), \
                mock.patch.object(LANDLOCK, "Link", side_effect=error):
            ondemand.connect()
        self.assertTrue(client.closed)
        self.assertTrue(server.closed)
        self.assertEqual(ondemand.waiting, [])
        self.assertEqual(ondemand.links, set())

    def test_start_survives_fork_eagain(self):
        ondemand = make_ondemand(pid=None)
        waiting = FakeSocket()
        ondemand.waiting = [waiting]
        error = OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
        with mock.patch.object(LANDLOCK.os, "fork", side_effect=error):
            ondemand.start()
        self.assertIsNone(ondemand.pid)
        self.assertTrue(waiting.closed)
        self.assertEqual(ondemand.waiting, [])

    def test_start_survives_emfile_opening_the_pidfd(self):
        ondemand = make_ondemand(pid=None)
        waiting = FakeSocket()
        ondemand.waiting = [waiting]
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(LANDLOCK.os, "fork", return_value=12345), \
                mock.patch.object(LANDLOCK.os, "pidfd_open", side_effect=error), \
                mock.patch.object(LANDLOCK, "terminate") as terminate:
            ondemand.start()
        self.assertIsNone(ondemand.pid)
        terminate.assert_called_once_with([12345])
        self.assertTrue(waiting.closed)
        self.assertEqual(ondemand.waiting, [])

    def test_start_survives_emfile_registering_the_pidfd(self):
        ondemand = make_ondemand(pid=None)
        waiting = FakeSocket()
        ondemand.waiting = [waiting]
        pidfd, other = os.pipe()
        self.addCleanup(os.close, other)
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch.object(LANDLOCK.os, "fork", return_value=12345), \
                mock.patch.object(LANDLOCK.os, "pidfd_open", return_value=pidfd), \
                mock.patch.object(ondemand.sel, "register", side_effect=error), \
                mock.patch.object(LANDLOCK, "terminate") as terminate:
            ondemand.start()
        self.assertIsNone(ondemand.pid)
        terminate.assert_called_once_with([12345])
        self.assertTrue(waiting.closed)
        with self.assertRaises(OSError):
            os.fstat(pidfd)


class RunAttachedTests(unittest.TestCase):
    def test_sources_that_are_standard_descriptors_are_moved_before_dup2(self):
        error = OSError(errno.EIO, os.strerror(errno.EIO))
        with mock.patch.object(LANDLOCK.os, "setsid"), \
                mock.patch.object(LANDLOCK.fcntl, "fcntl",
                                  side_effect=[10, 11, 12]) as duplicate, \
                mock.patch.object(LANDLOCK.os, "dup2") as dup2, \
                mock.patch.object(LANDLOCK.os, "close") as close, \
                mock.patch.object(LANDLOCK.os, "closerange"), \
                mock.patch.object(LANDLOCK.os, "chdir"), \
                mock.patch.object(LANDLOCK, "reset_signals"), \
                mock.patch.object(LANDLOCK.os, "write"), \
                mock.patch.object(LANDLOCK.os, "execvpe", side_effect=error), \
                mock.patch.object(LANDLOCK.os, "_exit", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                LANDLOCK.run_attached(["cmd"], {}, [0, 1, 2], False)
        self.assertEqual(duplicate.call_args_list, [
            mock.call(fd, LANDLOCK.fcntl.F_DUPFD, 3) for fd in (0, 1, 2)])
        self.assertEqual(dup2.call_args_list, [
            mock.call(10, 0), mock.call(11, 1), mock.call(12, 2)])
        self.assertEqual(close.call_args_list, [mock.call(10), mock.call(11), mock.call(12)])

    def test_an_unwritable_standard_error_still_ends_the_child(self):
        error = OSError(errno.EIO, os.strerror(errno.EIO))
        bad = OSError(errno.EBADF, os.strerror(errno.EBADF))
        with mock.patch.object(LANDLOCK.os, "setsid"), \
                mock.patch.object(LANDLOCK.os, "dup2"), \
                mock.patch.object(LANDLOCK.os, "closerange"), \
                mock.patch.object(LANDLOCK.os, "chdir"), \
                mock.patch.object(LANDLOCK, "reset_signals"), \
                mock.patch.object(LANDLOCK.os, "write", side_effect=bad), \
                mock.patch.object(LANDLOCK.os, "execvpe", side_effect=error), \
                mock.patch.object(LANDLOCK.os, "_exit",
                                  side_effect=SystemExit) as ended:
            with self.assertRaises(SystemExit):
                LANDLOCK.run_attached(["cmd"], {}, [3, 4, 5], False)
        ended.assert_called_once_with(127)


class FinishSignalTests(unittest.TestCase):
    def test_finish_still_dies_by_sigpipe_when_python_ignores_it(self):
        code = r"""
import importlib.util, signal, sys
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("sandbox_landlock_finish", sys.argv[1])
module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(module)
signal.signal(signal.SIGPIPE, signal.SIG_IGN)
module.finish(signal.SIGPIPE)
"""
        result = subprocess.run([sys.executable, "-I", "-c", code,
                                 str(repo_path("sandbox-landlock"))],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, -signal.SIGPIPE, result.stderr)


SERVE_WRAPPER = r"""
import os, runpy, sys, time

module = runpy.run_path(sys.argv[1])
base, outside, timeout = sys.argv[2], sys.argv[3], float(sys.argv[4])
real_external = module["external"]


def external(conn):
    try:
        if conn.getpeername() == b"\0" + outside.encode():
            return True
    except OSError:
        pass
    return real_external(conn)


listener = module["listen"](base)
game = os.fork()
if game == 0:
    while not os.path.exists(os.path.join(base, "game-exit")):
        time.sleep(0.01)
    os._exit(0)
open(os.path.join(base, "ready"), "w").close()
serve = module["serve"]
serve.__globals__["external"] = external
serve.__globals__["ATTACH_TIMEOUT"] = timeout
serve(listener, game)
"""


class AttachServeTests(unittest.TestCase):
    def start_serve(self, base, outside, timeout):
        return subprocess.Popen(
            [sys.executable, "-I", "-c", SERVE_WRAPPER,
             str(repo_path("sandbox-landlock")), str(base), outside, str(timeout)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def stop_serve(self, process):
        if process.poll() is None:
            process.kill()
            process.wait()
        _, err = process.communicate()
        if err:
            print(err, file=sys.stderr)

    def test_same_namespace_peer_is_not_external(self):
        first, second = socket.socketpair()
        try:
            self.assertFalse(LANDLOCK.external(second))
        finally:
            first.close()
            second.close()

    def test_a_client_awake_with_nothing_to_read_is_not_hung_up(self):
        class Finished(Exception):
            pass

        class Scripted:
            def __init__(self, events):
                self.events = list(events)

            def register(self, fileobj, events, data=None):
                pass

            def unregister(self, fileobj):
                pass

            def select(self, timeout=None):
                if not self.events:
                    raise Finished
                return [self.events.pop(0)]

        conn = mock.Mock()
        conn.recv = mock.Mock(
            side_effect=BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN)))
        listener = mock.Mock()
        listener.accept.return_value = (conn, None)
        rounds = [
            (mock.Mock(data=("listen", None), fileobj=listener), None),
            (mock.Mock(data=("pending", conn), fileobj=conn), None),
            (mock.Mock(data=("client", 4242), fileobj=conn), None),
        ]
        with mock.patch.object(LANDLOCK.selectors, "DefaultSelector",
                               return_value=Scripted(rounds)), \
                mock.patch.object(LANDLOCK.signal, "signal"), \
                mock.patch.object(LANDLOCK.os, "pidfd_open",
                                  side_effect=[9, 10]), \
                mock.patch.object(LANDLOCK, "external", return_value=True), \
                mock.patch.object(LANDLOCK, "attach", return_value=(4242, None)), \
                mock.patch.object(LANDLOCK.os, "killpg") as killpg:
            with self.assertRaises(Finished):
                LANDLOCK.serve(listener, 777)
        conn.recv.assert_called_once_with(4096)
        conn.close.assert_not_called()
        killpg.assert_not_called()

    def test_inner_connection_is_rejected_and_game_exit_is_not_stalled(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = f"outside-{os.getpid()}-{time.monotonic_ns()}"
            process = self.start_serve(base, outside, 5)
            try:
                wait_for(base / "ready")
                inner = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                try:
                    inner.connect(str(base / "socket"))
                    inner.settimeout(3)
                    started = time.monotonic()
                    self.assertEqual(read_closed(inner), b"")
                    self.assertLess(time.monotonic() - started, 1)
                finally:
                    inner.close()

                stalled = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                try:
                    stalled.bind(f"\0{outside}")
                    stalled.connect(str(base / "socket"))
                    stalled.settimeout(5)
                    time.sleep(0.2)
                    started = time.monotonic()
                    (base / "game-exit").touch()
                    process.wait(timeout=3)
                    self.assertLess(time.monotonic() - started, 2)
                    self.assertEqual(process.returncode, 0)
                    self.assertEqual(read_closed(stalled), b"")
                finally:
                    stalled.close()
            finally:
                self.stop_serve(process)

    def test_stalled_request_is_closed_after_its_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = f"outside-{os.getpid()}-{time.monotonic_ns()}"
            timeout = 1.0
            process = self.start_serve(base, outside, timeout)
            try:
                wait_for(base / "ready")
                stalled = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                try:
                    stalled.bind(f"\0{outside}")
                    stalled.connect(str(base / "socket"))
                    stalled.settimeout(timeout / 2)
                    with self.assertRaises(socket.timeout):
                        stalled.recv(1)     # still waiting, not closed at once
                    stalled.settimeout(3)
                    self.assertEqual(read_closed(stalled), b"")
                    self.assertIsNone(process.poll())
                    (base / "game-exit").touch()
                    process.wait(timeout=3)
                    self.assertEqual(process.returncode, 0)
                finally:
                    stalled.close()
            finally:
                self.stop_serve(process)


FAKE_ABI_WRAPPER = r"""
import runpy, sys

module = runpy.run_path(sys.argv[1])


class Syscall:
    restype = None

    def __call__(self, *args):
        return -1


class Libc:
    def __init__(self):
        self.syscall = Syscall()

    def prctl(self, *args):
        return 0


module["ctypes"].CDLL = lambda *args, **kwargs: Libc()
sys.argv = [sys.argv[1]] + sys.argv[2:]
module["main"]()
"""


class WithoutLandlockTests(unittest.TestCase):
    def test_attach_listener_is_not_created_without_landlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / "ran"
            code = f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"
            result = subprocess.run(
                [sys.executable, "-I", "-c", FAKE_ABI_WRAPPER,
                 str(repo_path("sandbox-landlock")), "--attach", str(base), "--",
                 sys.executable, "-I", "-c", code],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(marker.exists())
            self.assertFalse((base / "socket").exists())
            self.assertIn("no Landlock", result.stderr)
            self.assertIn("--attach needs Landlock", result.stderr)


class AttachListenerTests(unittest.TestCase):
    def test_listener_socket_is_private_and_nonblocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("socket", LANDLOCK.WINDOWS_SOCKET):
                listener = LANDLOCK.listen(tmp, name)
                try:
                    mode = os.stat(os.path.join(tmp, name)).st_mode
                    self.assertEqual(stat.S_IMODE(mode), 0o600)
                    self.assertFalse(listener.getblocking())
                finally:
                    listener.close()


# The real starter, with its rules and domains, but taking requests from this
# process: sandbox-game's PID namespace, which tells the outside apart, is not
# here.
STARTER_WRAPPER = r"""
import runpy, sys

module = runpy.run_path(sys.argv[1])
module["serve"].__globals__["external"] = lambda conn: True
sys.argv = sys.argv[1:]
module["serve"].__globals__["main"]()
"""

# Lets anyone trace it, as Wine does, so that Yama's ptrace_scope is not
# what decides; says where it is and waits to be told to end.
GAME = r"""
import ctypes, os, sys, time
ctypes.CDLL(None).prctl(0x59616d61, ctypes.c_ulong(-1), 0, 0, 0)
pidfile = os.path.join(sys.argv[1], "game.pid")
open(pidfile + ".new", "w").write(str(os.getpid()))
os.rename(pidfile + ".new", pidfile)
while not os.path.exists(os.path.join(sys.argv[1], "game-exit")):
    time.sleep(0.01)
"""

# What a program in one domain can do to the processes named in TARGETS:
# signal it, read its /proc/PID/environ, read its memory.
PROBE = r"""
import ctypes, json, os, sys

libc = ctypes.CDLL(None, use_errno=True)


class iovec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("len", ctypes.c_size_t)]


def signal(pid):
    try:
        os.kill(pid, 0)
        return "reached"
    except PermissionError:
        return "refused"


def environ(pid):
    try:
        open(f"/proc/{pid}/environ", "rb").read()
        return "reached"
    except OSError:
        return "refused"


def memory(pid):
    try:
        start = int(open(f"/proc/{pid}/maps").readline().split("-")[0], 16)
    except OSError:
        return "refused"
    buf = ctypes.create_string_buffer(4)
    got = libc.process_vm_readv(pid, ctypes.byref(iovec(ctypes.addressof(buf), 4)), 1,
                                ctypes.byref(iovec(start, 4)), 1, 0)
    return "reached" if got == 4 else "refused"


targets = json.loads(sys.argv[1])
print(json.dumps({name: [signal(pid), environ(pid)] + ([memory(pid)] if name == "game" else [])
                  for name, pid in targets.items()}))
"""


def landlock_abi():
    result = subprocess.run([sys.executable, "-I", str(repo_path("sandbox-landlock")), "--abi"],
                            capture_output=True, text=True, timeout=10)
    return int(result.stdout.strip() or 0)


@unittest.skipIf(landlock_abi() < 6, "needs Landlock that scopes signals (ABI 6)")
class RunningStarter(unittest.TestCase):
    """The starter's domains, as sandbox-game sets them up, in this process's
    namespaces."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.starter = subprocess.Popen(
            [sys.executable, "-I", "-c", STARTER_WRAPPER, str(repo_path("sandbox-landlock")),
             "--rw", "/", "--attach", str(self.base), "--",
             sys.executable, "-I", "-c", GAME, str(self.base)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.stop)
        wait_for(self.base / "game.pid")
        self.game = int((self.base / "game.pid").read_text())
        stat_fields = Path(f"/proc/{self.game}/stat").read_text().rsplit(")", 1)[1].split()
        self.windows_starter = int(stat_fields[1])

    def stop(self):
        (self.base / "game-exit").touch()
        try:
            self.starter.wait(timeout=10)
        finally:
            if self.starter.poll() is None:
                self.starter.kill()
                self.starter.wait()
            self.starter.stderr.close()

    def request(self, socket_name, argv, stdio=None):
        """Sends ARGV to the starter on SOCKET_NAME; returns the connection."""
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        conn.connect(str(self.base / socket_name))
        null = os.open(os.devnull, os.O_RDWR)
        try:
            socket.send_fds(conn, [json.dumps({"argv": argv, "env": {}}).encode()],
                            stdio or [null, null, null])
        finally:
            os.close(null)
        return conn

    def run_in(self, socket_name, code, *args):
        """CODE run by the starter on SOCKET_NAME: (status, stdout)."""
        read_end, write_end = os.pipe()
        null = os.open(os.devnull, os.O_RDWR)
        try:
            conn = self.request(socket_name, [sys.executable, "-I", "-c", code, *args],
                                [null, write_end, null])
        finally:
            os.close(null)
            os.close(write_end)
        with conn, os.fdopen(read_end, "rb") as output:
            conn.settimeout(15)
            out = output.read()
            msg = conn.recv(4096)
        return json.loads(msg)["status"], out.decode()

    def staying(self, socket_name):
        """A program the starter on SOCKET_NAME keeps running: its PID."""
        pidfile = self.base / f"{socket_name}.pid"
        conn = self.request(socket_name, ["/bin/sh", "-c", f'echo $$ > "{pidfile}.new"; '
                                          f'mv "{pidfile}.new" "{pidfile}"; exec sleep 30'])
        self.addCleanup(conn.close)
        wait_for(pidfile)
        return int(pidfile.read_text())


class AttachDomainTests(RunningStarter):
    def probe(self, socket_name, **targets):
        status, out = self.run_in(socket_name, PROBE, json.dumps(targets))
        self.assertEqual(status, 0)
        return json.loads(out)

    def test_both_sockets_are_made_and_the_game_is_two_starters_down(self):
        for name in ("socket", LANDLOCK.WINDOWS_SOCKET):
            self.assertTrue(stat.S_ISSOCK(os.stat(self.base / name).st_mode), name)
        parent = Path(f"/proc/{self.windows_starter}/stat").read_text().rsplit(")", 1)[1].split()[1]
        self.assertEqual(int(parent), self.starter.pid)

    def test_a_windows_program_reaches_the_game_but_nothing_native(self):
        # A Windows program is the game's to take over through Wine: it may
        # read the game's memory, as Cheat Engine does, but neither signal
        # nor trace the starter, which serves every later attach, nor a
        # native program such as a shell the user types into.
        native = self.staying("socket")
        other = self.staying(LANDLOCK.WINDOWS_SOCKET)
        seen = self.probe(LANDLOCK.WINDOWS_SOCKET, starter=self.starter.pid,
                          windows_starter=self.windows_starter, native=native,
                          windows=other, game=self.game)
        self.assertEqual(seen["starter"], ["refused", "refused"])
        self.assertEqual(seen["native"], ["refused", "refused"])
        # Its own starter it may signal, as the game could end the game; not
        # dumpable, the starter keeps its descriptors to itself.
        self.assertEqual(seen["windows_starter"], ["reached", "refused"])
        self.assertEqual(seen["windows"], ["reached", "reached"])
        self.assertEqual(seen["game"], ["reached", "reached", "reached"])

    def test_a_native_program_reaches_windows_ones_and_the_game(self):
        windows = self.staying(LANDLOCK.WINDOWS_SOCKET)
        seen = self.probe("socket", starter=self.starter.pid,
                          windows_starter=self.windows_starter, windows=windows, game=self.game)
        self.assertEqual(seen["starter"], ["reached", "refused"])
        self.assertEqual(seen["windows_starter"], ["reached", "refused"])
        self.assertEqual(seen["windows"], ["reached", "reached"])
        self.assertEqual(seen["game"], ["reached", "reached", "reached"])

    def test_the_game_reaches_neither_kind_of_program(self):
        native = self.staying("socket")
        windows = self.staying(LANDLOCK.WINDOWS_SOCKET)
        # The game's domain, entered as the game was: once more below the
        # Windows starter's. A probe the Windows starter starts, restricted
        # again with the same rules, stands in for the game.
        restricted = (
            "import runpy, sys\n"
            "module = runpy.run_path(sys.argv[1])\n"
            "sys.argv = [sys.argv[1], '--rw', '/', '--', sys.executable, '-I', '-c',\n"
            "            sys.argv[2], sys.argv[3]]\n"
            "module['main']()\n")
        status, out = self.run_in(LANDLOCK.WINDOWS_SOCKET, restricted,
                                  str(repo_path("sandbox-landlock")), PROBE,
                                  json.dumps({"native": native, "windows": windows,
                                              "windows_starter": self.windows_starter}))
        self.assertEqual(status, 0)
        seen = json.loads(out)
        self.assertEqual(seen["native"], ["refused", "refused"])
        self.assertEqual(seen["windows"], ["refused", "refused"])
        self.assertEqual(seen["windows_starter"], ["refused", "refused"])

    def test_the_game_exit_status_comes_through_both_starters(self):
        (self.base / "game-exit").touch()
        self.assertEqual(self.starter.wait(timeout=10), 0)

    def test_a_signal_to_the_starter_reaches_the_game(self):
        self.starter.send_signal(signal.SIGTERM)
        self.assertEqual(self.starter.wait(timeout=10), -signal.SIGTERM)
        for _ in range(100):
            if not Path(f"/proc/{self.game}").exists():
                break
            time.sleep(0.05)
        self.assertFalse(Path(f"/proc/{self.game}").exists())


ATTACH = (repo_path("sandbox-attach")).read_text()
CLIENT = ATTACH.split("\nread -r -d '' CLIENT <<'EOF' || true\n", 1)[1].split("\nEOF\n", 1)[0]
# Which of stdin, stdout and stderr are a terminal, then a line from stdin.
TTY_CHECK = ['/bin/sh', '-c', 'for f in 0 1 2; do if [ -t $f ]; then echo "$f tty"; '
             'else echo "$f pipe"; fi; done; read line; echo "got $line"; echo err >&2; exit 3']


def read_until_closed(fd, timeout=5):
    out, deadline = b"", time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not select.select([fd], [], [], 0.1)[0]:
            continue
        try:
            data = os.read(fd, 4096)
        except OSError:                 # EIO: the terminal's last holder is gone
            break
        if not data:
            break
        out += data
    return out


def waiting_input(tty):
    """What is typed at terminal TTY and not read yet."""
    fd = os.open(tty, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    try:
        return os.read(fd, 64)
    except BlockingIOError:
        return b""
    finally:
        os.close(fd)


def gone(pid, timeout=5):
    """Whether process PID has ended, or become a zombie, within TIMEOUT."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if "Z" in Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1][:3]:
                return True
        except FileNotFoundError:
            return True
        time.sleep(0.05)
    return False


class ClientRelayTests(RunningStarter):
    """sandbox-attach's client never hands a terminal of the user's in."""

    def client(self, socket_name, argv, **streams):
        return subprocess.Popen([sys.executable, "-I", "-c", CLIENT,
                                 str(self.base / socket_name), *argv], **streams)

    def test_a_terminal_on_stdout_and_stderr_goes_in_as_one_pipe(self):
        # One pipe, not one each, so what the program writes to both comes
        # out in the order it was written.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            client = self.client(LANDLOCK.WINDOWS_SOCKET, TTY_CHECK,
                                 stdin=subprocess.PIPE, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        client.communicate(b"piped\n", timeout=15)
        self.assertEqual(client.returncode, 3)
        self.assertEqual(read_until_closed(master).replace(b"\r\n", b"\n"),
                         b"0 pipe\n1 pipe\n2 pipe\ngot piped\nerr\n")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            client = self.client("socket", ["/bin/sh", "-c", 'echo a; echo b >&2; echo c; '
                                            'test "$(readlink /proc/$$/fd/1)" = '
                                            '"$(readlink /proc/$$/fd/2)" && echo same'],
                                 stdin=subprocess.DEVNULL, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        self.assertEqual(client.wait(timeout=15), 0)
        self.assertEqual(read_until_closed(master).replace(b"\r\n", b"\n"), b"a\nb\nc\nsame\n")

    def test_a_terminal_on_stdin_is_left_to_the_shell(self):
        # Read here, input would be taken whether or not the program wanted
        # it, and lost to the shell; in the background it would wait for a
        # key. The program reads nothing, and what was typed stays.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        name = os.ttyname(slave)
        os.write(master, b"typed\n")
        try:
            client = self.client(LANDLOCK.WINDOWS_SOCKET, TTY_CHECK, stdin=slave,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        finally:
            os.close(slave)
        out, err = client.communicate(timeout=15)
        self.assertEqual(client.returncode, 3)
        self.assertEqual(out, b"0 pipe\n1 pipe\n2 pipe\ngot \n")
        self.assertEqual(err, b"err\n")
        self.assertEqual(waiting_input(name), b"typed\n")

    def test_a_program_that_never_reads_its_terminal_input_still_ends(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            client = self.client("socket", ["/bin/sh", "-c", "echo done"], stdin=slave,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        finally:
            os.close(slave)
        out, _ = client.communicate(timeout=15)
        self.assertEqual((client.returncode, out), (0, b"done\n"))

    def test_something_left_writing_neither_keeps_the_client_nor_the_terminal(self):
        # What the program leaves running and writing does not keep
        # sandbox-attach from ending, and its output stops when it ends.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        pidfile = self.base / "writer.pid"
        try:
            client = self.client("socket", [
                "/bin/sh", "-c", f'(echo $(exec sh -c \'echo $PPID\') > "{pidfile}.new"; '
                f'mv "{pidfile}.new" "{pidfile}"; '
                'while :; do echo spam; sleep 0.05; done) & exit 0'],
                stdin=subprocess.DEVNULL, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        started = time.monotonic()
        self.assertEqual(client.wait(timeout=15), 0)
        self.assertLess(time.monotonic() - started, 3)
        wait_for(pidfile)
        if not gone(int(pidfile.read_text())):
            self.fail("the writer left running outlived sandbox-attach's relay")

    def test_terminals_of_their_own_on_stdout_and_stderr_go_in_as_two_pipes(self):
        out_master, out_slave = pty.openpty()
        self.addCleanup(os.close, out_master)
        err_master, err_slave = pty.openpty()
        self.addCleanup(os.close, err_master)
        try:
            client = self.client("socket", ["/bin/sh", "-c", 'echo out; echo err >&2; '
                                            'test "$(readlink /proc/$$/fd/1)" != '
                                            '"$(readlink /proc/$$/fd/2)" && echo apart'],
                                 stdin=subprocess.DEVNULL, stdout=out_slave, stderr=err_slave)
        finally:
            os.close(out_slave)
            os.close(err_slave)
        self.assertEqual(client.wait(timeout=15), 0)
        self.assertEqual(read_until_closed(out_master).replace(b"\r\n", b"\n"), b"out\napart\n")
        self.assertEqual(read_until_closed(err_master).replace(b"\r\n", b"\n"), b"err\n")

    def test_what_is_typed_after_a_terminal_program_ends_is_left_to_the_shell(self):
        # At a terminal, once the program has ended, sandbox-attach reads only
        # what is left of its output -- no longer than DRAIN, even with
        # something it left still writing, past the hangup -- and what is
        # typed meanwhile is the shell's, not the sandbox's.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        name = os.ttyname(slave)
        pidfile = self.base / "program.pid"
        try:
            client = self.client("socket", [
                "/bin/sh", "-c", '(trap "" HUP; while echo spam; do sleep 0.05; done) & '
                f'echo $$ > "{pidfile}.new"; mv "{pidfile}.new" "{pidfile}"; exec sleep 0.5'],
                stdin=slave, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        self.addCleanup(lambda: client.poll() is None and client.kill())
        started = time.monotonic()
        wait_for(pidfile)
        self.assertTrue(gone(int(pidfile.read_text())))
        time.sleep(0.3)                 # for the client to hear it ended; DRAIN is 1 s
        os.write(master, b"typed\n")
        self.assertEqual(client.wait(timeout=15), 0)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(waiting_input(name), b"typed\n")

    def test_a_closed_stderr_is_neither_the_connection_nor_a_pipe(self):
        # Closed, stderr's number would be the first the connection or a pipe
        # got, and go in as the program's stderr: /dev/null takes it first.
        client = self.client("socket", ["/bin/sh", "-c", 'read line; echo "got $line"; '
                                        'echo lost >&2'],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             preexec_fn=lambda: os.close(2))
        out, _ = client.communicate(b"typed\n", timeout=15)
        self.assertEqual((client.returncode, out), (0, b"got typed\n"))


# As STARTER_WRAPPER, but the starter for Windows programs is sent SIGINT as
# soon as it has started the game, before it passes signals on: as a Ctrl-C
# at the terminal can reach it.
EARLY_SIGNAL_WRAPPER = r"""
import os, runpy, signal, sys

module = runpy.run_path(sys.argv[1])
g = module["serve"].__globals__
g["external"] = lambda conn: True
real_start_game = g["start_game"]


def start_game(*args):
    pid = real_start_game(*args)
    os.kill(os.getpid(), signal.SIGINT)
    return pid


g["start_game"] = start_game
sys.argv = sys.argv[1:]
g["main"]()
"""


@unittest.skipIf(landlock_abi() < 6, "needs Landlock that scopes signals (ABI 6)")
class EarlySignalTests(unittest.TestCase):
    def test_a_signal_before_the_starter_serves_still_reaches_the_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            starter = subprocess.Popen(
                [sys.executable, "-I", "-c", EARLY_SIGNAL_WRAPPER, str(repo_path("sandbox-landlock")),
                 "--rw", "/", "--attach", str(base), "--",
                 sys.executable, "-I", "-c", GAME, str(base)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                _, err = starter.communicate(timeout=10)
            finally:
                (base / "game-exit").touch()
                if starter.poll() is None:
                    starter.kill()
                    starter.communicate()
                # A game left without its starter is no one's to end.
                try:
                    game = int((base / "game.pid").read_text())
                    if str(base).encode() in Path(f"/proc/{game}/cmdline").read_bytes():
                        os.kill(game, signal.SIGKILL)
                except (OSError, ValueError):
                    pass
            self.assertEqual(starter.returncode, -signal.SIGINT, err)
            self.assertNotIn(b"starter for Windows programs", err)

    def test_attach_closes_inherited_fds_from_outer_domain(self):
        # Inheritable fds >= 3 from an outer display server (such as a DRM or
        # Wayland fd left without O_CLOEXEC) must be closed by sandbox-landlock
        # --attach before starting the game or attach starters.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            leaked_file = base / "secret-node"
            leaked_file.write_text("render-node")
            raw = os.open(leaked_file, os.O_RDONLY)
            fd = 42
            os.dup2(raw, fd, inheritable=True)
            os.close(raw)
            try:
                probe = (
                    "import json, os, sys\n"
                    "fds = {}\n"
                    "for f in os.listdir('/proc/self/fd'):\n"
                    "    try: fds[int(f)] = os.readlink(f'/proc/self/fd/{f}')\n"
                    "    except OSError: pass\n"
                    "open(sys.argv[1], 'w').write(json.dumps(fds))\n"
                )
                out = base / "fds.json"
                res = subprocess.run(
                    [str(repo_path("sandbox-landlock")), "--rw", "/", "--attach", str(base), "--",
                     sys.executable, "-I", "-c", probe, str(out)],
                    pass_fds=(fd,), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr.decode())
                seen = json.loads(out.read_text())
                self.assertNotIn(str(fd), seen, f"inherited fd {fd} leaked into game: {seen}")
                self.assertNotIn(str(leaked_file), seen.values())
            finally:
                os.close(fd)


def has_unix_connect():
    res = subprocess.run(
        [str(repo_path("sandbox-landlock")), "--has-unix-connect"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0


class UnixConnectOnlyTests(unittest.TestCase):
    def test_rejects_conflicting_unix_connect_modes(self):
        res = subprocess.run(
            [str(repo_path("sandbox-landlock")),
             "--unix-connect-where-writable", "--unix-connect-only",
             "--rw", "/", "--", "/bin/true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(res.returncode, 0)

    @unittest.skipUnless(has_unix_connect(), "needs Landlock RESOLVE_UNIX support")
    def test_unix_connect_only_blocks_sockets_inside_writable_shares(self):
        # Place an unpermitted disposable Unix socket INSIDE a --rw share to
        # verify --unix-connect-only does not grant implicit connect rights to
        # writable paths, while file writes there and explicitly allowed
        # --unix-connect sockets continue to work.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rw_share = base / "rw-share"
            sock_dir = base / "priv-sock"
            rw_share.mkdir()
            sock_dir.mkdir()
            denied_sock_path = rw_share / "blocked.sock"
            allowed_sock_path = sock_dir / "allowed.sock"
            s_denied = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s_allowed = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(s_denied.close)
            self.addCleanup(s_allowed.close)
            s_denied.bind(str(denied_sock_path))
            s_denied.listen(4)
            s_allowed.bind(str(allowed_sock_path))
            s_allowed.listen(4)

            probe = (
                "import errno, json, socket, sys\n"
                "rw_file, denied_p, allowed_p = sys.argv[1:4]\n"
                "res = {}\n"
                "with open(rw_file, 'w') as f:\n"
                "    f.write('ok')\n"
                "res['wrote'] = True\n"
                "for key, path in (('denied', denied_p), ('allowed', allowed_p)):\n"
                "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                "    try:\n"
                "        s.connect(path)\n"
                "        res[key] = 0\n"
                "    except OSError as e:\n"
                "        res[key] = e.errno\n"
                "    finally:\n"
                "        s.close()\n"
                "print(json.dumps(res))\n"
            )
            rw_file = rw_share / "marker.txt"
            res = subprocess.run(
                [str(repo_path("sandbox-landlock")),
                 "--require", "fs,scope,unix",
                 "--unix-connect-only",
                 "--ro", "/usr", "--ro", "/lib", "--ro", "/lib64", "--ro", "/etc",
                 "--ro", "/bin", "--ro", "/sbin",
                 "--rw", str(rw_share),
                 "--unix-connect", str(allowed_sock_path),
                 "--", sys.executable, "-I", "-c", probe,
                 str(rw_file), str(denied_sock_path), str(allowed_sock_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr.decode())
            seen = json.loads(res.stdout.decode())
            self.assertTrue(seen["wrote"])
            self.assertEqual(rw_file.read_text(), "ok")
            self.assertEqual(seen["denied"], errno.EACCES,
                             f"expected EACCES on socket inside --rw share, got {seen}")
            self.assertEqual(seen["allowed"], 0,
                             f"expected explicit --unix-connect socket to succeed, got {seen}")

            # Contrast: --unix-connect-where-writable permits sockets in --rw,
            # proving the test distinguishes the two modes.
            res_w = subprocess.run(
                [str(repo_path("sandbox-landlock")),
                 "--require", "fs,scope,unix",
                 "--unix-connect-where-writable",
                 "--ro", "/usr", "--ro", "/lib", "--ro", "/lib64", "--ro", "/etc",
                 "--ro", "/bin", "--ro", "/sbin",
                 "--rw", str(rw_share),
                 "--", sys.executable, "-I", "-c", probe,
                 str(rw_file), str(denied_sock_path), str(allowed_sock_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=15)
            self.assertEqual(res_w.returncode, 0, res_w.stderr.decode())
            seen_w = json.loads(res_w.stdout.decode())
            self.assertEqual(seen_w["denied"], 0,
                             f"expected --unix-connect-where-writable to allow --rw socket, got {seen_w}")
            self.assertEqual(seen_w["allowed"], errno.EACCES,
                             f"expected unpermitted external socket to fail with EACCES, got {seen_w}")


if __name__ == "__main__":
    unittest.main()
