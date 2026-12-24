"""Wayland and X11 taskbar matching against local sockets."""
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths  # noqa: E402,F401  (takes the user's settings out of the environment)

HELPER = Path(__file__).resolve().parents[1] / "src/sandbox-display"
relay = runpy.run_path(str(HELPER))
APP_ID = "sandbox-game-Test"


def words(*values):
    return struct.pack(f"={len(values)}I", *values)


def string(value):
    raw = value.encode() + b"\0"
    return words(len(raw)) + raw + b"\0" * (-len(raw) % 4)


def message(obj, opcode, args=b""):
    return words(obj, ((8 + len(args)) << 16) | opcode) + args


REGISTRY = message(1, 1, words(2))
BASE = message(2, 0, words(17) + string("xdg_wm_base") + words(6, 3))
SURFACE = message(3, 2, words(4, 8))
TOPLEVEL = message(4, 1, words(5))
CREATE = REGISTRY + BASE + SURFACE + TOPLEVEL
SET_ID = message(5, 3, string(APP_ID))


def x11_pad(data):
    return data + b"\0" * (-len(data) % 4)


def x11_setup_req(order="<", auth_name=b"", auth_data=b""):
    byte = ord("l") if order == "<" else ord("B")
    return (struct.pack(order + "BxHHHHxx", byte, 11, 0, len(auth_name), len(auth_data))
            + x11_pad(auth_name) + x11_pad(auth_data))


def x11_setup_reply(order="<", base=0x00400000, mask=0x001fffff, roots=(0x00000100,)):
    vendor = x11_pad(b"TestX")
    screens = bytearray()
    for root in roots:
        # 40-byte SCREEN header (ndepths = 1 at offset 39) + 1 DEPTH (0 visuals)
        screen = bytearray(40)
        struct.pack_into(order + "I", screen, 0, root)
        screen[39] = 1
        screens.extend(screen)
        screens.extend(struct.pack(order + "BxHxxxx", 24, 0))
    body = (struct.pack(order + "IIIIHHBBBBBBBBxxxx",
                        1, base, mask, 256, 5, 0xffff, len(roots), 0,
                        0, 0, 32, 32, 8, 255)
            + vendor + screens)
    return struct.pack(order + "BxHHH", 1, 11, 0, len(body) // 4) + body


def x11_create_window(wid, parent, order="<"):
    return struct.pack(order + "BBHIIhhHHHHII",
                       1, 24, 8, wid, parent, 0, 0, 100, 100, 0, 1, 0, 0)


def x11_destroy_window(wid, order="<"):
    return struct.pack(order + "BBHI", 4, 0, 2, wid)


def x11_map_window(wid, order="<"):
    return struct.pack(order + "BBHI", 8, 0, 2, wid)


def x11_change_prop(wid, prop, kind, fmt, data, order="<", mode=0, big=False):
    padded = x11_pad(data)
    units = len(data) // (fmt // 8)
    if big:
        return (struct.pack(order + "BBHIIIIB3xI",
                            18, mode, 0, 7 + len(padded) // 4,
                            wid, prop, kind, fmt, units) + padded)
    return (struct.pack(order + "BBHIIIB3xI",
                        18, mode, 6 + len(padded) // 4,
                        wid, prop, kind, fmt, units) + padded)


def x11_delete_prop(wid, prop, order="<"):
    return struct.pack(order + "BBHII", 19, 0, 3, wid, prop)


def x11_get_input_focus(order="<"):
    return struct.pack(order + "BBH", 43, 0, 1)


def x11_reply(seq, extra=b"", order="<"):
    padded = x11_pad(extra)
    return struct.pack(order + "BBHI", 1, 0, seq & 0xffff, len(padded) // 4) + bytes(24) + padded


def x11_error(seq, code=3, order="<"):
    return struct.pack(order + "BBH", 0, code, seq & 0xffff) + bytes(28)


def x11_event(code, seq, order="<"):
    return struct.pack(order + "BBH", code, 0, seq & 0xffff) + bytes(28)


def x11_xge(seq, extra=b"", order="<"):
    padded = x11_pad(extra)
    return struct.pack(order + "BBHI", 35, 131, seq & 0xffff, len(padded) // 4) + bytes(24) + padded


class WaylandTests(unittest.TestCase):
    def test_fragmented_and_combined_requests_and_late_changes(self):
        title = message(5, 2, string("Example"))
        commit = message(8, 6)
        requests = CREATE + title + commit + message(5, 3, string("old")) + message(5, 3, string("new"))
        expected = CREATE + SET_ID + title + commit + SET_ID + SET_ID
        for split in range(len(requests) + 1):
            stream = relay["WaylandRequests"](APP_ID)
            self.assertEqual(stream.feed(requests[:split]) + stream.feed(requests[split:]), expected)

    def test_unrelated_objects_and_reused_ids_pass_through(self):
        stream = relay["WaylandRequests"](APP_ID)
        self.assertEqual(stream.feed(CREATE), CREATE + SET_ID)
        destroy = message(5, 0) + message(4, 0) + message(3, 0)
        other = message(2, 0, words(18) + string("wl_shm") + words(1, 3))
        data = destroy + other + SURFACE + TOPLEVEL + message(5, 3, words(7))
        self.assertEqual(stream.feed(data), data)

    def test_malformed_request_is_rejected(self):
        for size in (0, 7, 9):
            with self.assertRaises(ValueError):
                relay["WaylandRequests"](APP_ID).feed(words(1, size << 16))

    def test_descriptors_survive_both_directions_and_partial_headers(self):
        for outbound in (True, False):
            with self.subTest(outbound=outbound), tempfile.TemporaryFile() as file:
                file.write(b"payload")
                file.flush()
                source, incoming = socket.socketpair()
                outgoing, target = socket.socketpair()
                with source, incoming, outgoing, target:
                    target.settimeout(3)
                    transform = relay["WaylandRequests"](APP_ID).feed if outbound else None
                    worker = threading.Thread(target=relay["relay"], args=(incoming, outgoing, transform),
                                              daemon=True)
                    worker.start()
                    socket.send_fds(source, [CREATE[:3]], [file.fileno()])
                    source.sendall(CREATE[3:])
                    data, fds, _, _ = socket.recv_fds(target, 4096, 4)
                    try:
                        self.assertEqual(len(fds), 1)
                        self.assertEqual(os.pread(fds[0], 7, 0), b"payload")
                    finally:
                        for fd in fds:
                            os.close(fd)
                    source.shutdown(socket.SHUT_WR)
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(data + target.recv(4096), CREATE + SET_ID if outbound else CREATE)

    def test_listener_handles_independent_clients_and_preserves_exit_status(self):
        with tempfile.TemporaryDirectory() as runtime, socket.socket(socket.AF_UNIX) as server:
            server.bind(runtime + "/wayland-0")
            server.listen()
            server.settimeout(5)
            script = """
import os, socket, sys
clients = [socket.socket(socket.AF_UNIX) for _ in range(2)]
for client in clients:
    client.connect(os.path.join(os.environ['XDG_RUNTIME_DIR'], os.environ['WAYLAND_DISPLAY']))
    client.sendall(bytes.fromhex(sys.argv[1]))
for client in clients:
    assert client.recv(1) == b'!'
sys.exit(37)
"""
            with subprocess.Popen([sys.executable, "-I", HELPER, "wayland", APP_ID, sys.executable, "-c",
                                   script, CREATE.hex()], env={**os.environ, "XDG_RUNTIME_DIR": runtime,
                                                              "WAYLAND_DISPLAY": "wayland-0"}) as proc:
                try:
                    for _ in range(2):
                        with server.accept()[0] as desktop:
                            desktop.settimeout(3)
                            expected = CREATE + SET_ID
                            self.assertEqual(desktop.recv(len(expected), socket.MSG_WAITALL), expected)
                            desktop.sendall(b"!")
                    self.assertEqual(proc.wait(timeout=5), 37)
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_child_signal_is_preserved(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with tempfile.TemporaryDirectory() as runtime:
                result = subprocess.run([sys.executable, "-I", HELPER, "wayland", APP_ID, "/bin/sh", "-c",
                                         f"kill -{int(sig)} $$"], timeout=5,
                                        env={**os.environ, "XDG_RUNTIME_DIR": runtime,
                                             "WAYLAND_DISPLAY": "wayland-0"})
                self.assertEqual(result.returncode, -sig)

    def test_wayland_socket_mode_rewrites_id_and_preserves_inherited_fds(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            host_dir = Path(tmp) / "host"
            listen_dir = Path(tmp) / "display"
            host_dir.mkdir()
            listen_dir.mkdir()
            host_sock = str(host_dir / "wayland-0")
            listen_sock = str(listen_dir / "wayland-0")
            server.bind(host_sock)
            server.listen()
            server.settimeout(5)
            r_fd, w_fd = os.pipe()
            try:
                os.write(w_fd, b"vmm-ok")
                os.close(w_fd)
                w_fd = -1
                script = """
import os, socket, sys
assert os.environ["XDG_RUNTIME_DIR"] == sys.argv[1]
assert os.environ["WAYLAND_DISPLAY"] == sys.argv[2]
assert os.read(int(sys.argv[3]), 6) == b"vmm-ok"
with socket.socket(socket.AF_UNIX) as client:
    client.connect(os.path.join(os.environ["XDG_RUNTIME_DIR"], os.environ["WAYLAND_DISPLAY"]))
    client.sendall(bytes.fromhex(sys.argv[4]))
    assert client.recv(1) == b"!"
sys.exit(41)
"""
                with subprocess.Popen(
                    [sys.executable, "-I", HELPER, "wayland-socket", host_sock, listen_sock, APP_ID,
                     sys.executable, "-c", script, str(listen_dir), "wayland-0", str(r_fd), CREATE.hex()],
                    pass_fds=(r_fd,),
                ) as proc:
                    try:
                        with server.accept()[0] as desktop:
                            desktop.settimeout(3)
                            expected = CREATE + SET_ID
                            self.assertEqual(desktop.recv(len(expected), socket.MSG_WAITALL), expected)
                            desktop.sendall(b"!")
                        self.assertEqual(proc.wait(timeout=5), 41)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            finally:
                os.close(r_fd)
                if w_fd >= 0:
                    os.close(w_fd)

    def test_descriptors_for_the_command_are_not_kept(self):
        # The VMM's render server and network must see it close them.
        with tempfile.TemporaryDirectory() as tmp:
            r_fd, w_fd = os.pipe()
            with subprocess.Popen(
                [sys.executable, "-I", HELPER, "wayland-socket", tmp + "/host", tmp + "/listen", APP_ID,
                 sys.executable, "-c", "import os, sys; os.close(int(sys.argv[1])); sys.stdin.read()",
                 str(w_fd)], pass_fds=(w_fd,), stdin=subprocess.PIPE,
            ) as proc:
                try:
                    os.close(w_fd)
                    self.assertTrue(select.select([r_fd], [], [], 5)[0], "the relay kept the descriptor")
                    self.assertEqual(os.read(r_fd, 1), b"")
                    self.assertIsNone(proc.poll())
                    proc.stdin.close()
                    self.assertEqual(proc.wait(timeout=5), 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    os.close(r_fd)

    def test_client_that_stops_sending_still_gets_its_reply(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            server.bind(tmp + "/wayland-0")
            server.listen()
            server.settimeout(5)
            client, ours = socket.socketpair()
            slots = threading.BoundedSemaphore(1)
            slots.acquire()
            worker = threading.Thread(target=relay["connection"], daemon=True, args=(
                ours, tmp + "/wayland-0", relay["WaylandRequests"](APP_ID), slots))
            worker.start()
            with client:
                client.settimeout(3)
                with server.accept()[0] as desktop:
                    desktop.settimeout(3)
                    client.sendall(CREATE)
                    client.shutdown(socket.SHUT_WR)
                    sent = b""
                    while chunk := desktop.recv(4096):
                        sent += chunk
                    self.assertEqual(sent, CREATE + SET_ID)
                    desktop.sendall(b"reply")
                self.assertEqual(client.recv(5, socket.MSG_WAITALL), b"reply")
                self.assertEqual(client.recv(1), b"")
            worker.join(3)
            self.assertFalse(worker.is_alive())


class X11Tests(unittest.TestCase):
    def _ready(self, order="<", base=0x00400000, mask=0x001fffff, roots=(0x100,), scope=None, app_id=APP_ID):
        stream = relay["X11Requests"](app_id, scope)
        req = x11_setup_req(order, b"MIT-MAGIC-COOKIE-1", b"1234567890abcdef")
        self.assertEqual(stream.feed(req), req)
        rep = x11_setup_reply(order, base=base, mask=mask, roots=roots)
        self.assertEqual(stream.events(rep), rep)
        return stream

    def test_fragmented_and_combined_change_property_rewritten_both_endians(self):
        wid = 0x00400001
        root = 0x100
        want_val = (APP_ID.encode() + b"\0") * 2
        for order in ("<", ">"):
            with self.subTest(order=order):
                create = x11_create_window(wid, root, order)
                title = x11_change_prop(wid, 39, 31, 8, b"Title", order)
                old_cls = x11_change_prop(wid, 67, 31, 8, b"old\0Old\0", order)
                new_cls = x11_change_prop(wid, 67, 31, 8, want_val, order)
                late_cls = x11_change_prop(wid, 67, 31, 8, b"later\0Later\0", order)
                mapped = x11_map_window(wid, order)
                requests = create + title + old_cls + mapped + late_cls
                expected = create + title + new_cls + mapped + new_cls
                for split in range(len(requests) + 1):
                    stream = self._ready(order=order, roots=(root,))
                    out = stream.feed(requests[:split]) + stream.feed(requests[split:])
                    self.assertEqual(out, expected)
                    # Sequence numbers did not shift when WM_CLASS was already set.
                    self.assertEqual(stream.inserted, [])
                    self.assertEqual(stream.retired, 0)

    def test_big_requests_foreign_windows_and_malformed_properties(self):
        stream = self._ready()
        wid = 0x00400002
        foreign = 0x00800002
        want_val = (APP_ID.encode() + b"\0") * 2
        big_cls = x11_change_prop(wid, 67, 31, 8, b"a\0B\0", big=True)
        expected_cls = x11_change_prop(wid, 67, 31, 8, want_val)
        foreign_cls = x11_change_prop(foreign, 67, 31, 8, b"other\0Other\0")
        wrong_type = x11_change_prop(wid, 67, 30, 8, b"a\0B\0")
        wrong_mode = x11_change_prop(wid, 67, 31, 8, b"a\0B\0", mode=2)
        # Malformed units field (claims 99 bytes in a 28-byte packet) passes unchanged.
        malformed = struct.pack("<BBHIIIB3xI", 18, 0, 7, wid, 67, 31, 8, 99) + b"abcd"
        # Large BIG-REQUESTS payload (PutImage-like opcode 72) streams intact.
        big_other = struct.pack("<BBHI", 72, 0, 0, 2 + 100) + b"\xab" * 400
        # XA_WM_CLIENT_MACHINE (36) on owned windows is replaced with NoOperation (127),
        # leaving foreign windows untouched and keeping sequence numbers aligned.
        own_machine = x11_change_prop(wid, 36, 31, 8, b"localhost")
        foreign_machine = x11_change_prop(foreign, 36, 31, 8, b"otherhost")
        noop = struct.pack("<BBH", 127, 0, 1)
        self.assertEqual(stream.feed(big_cls), expected_cls)
        self.assertEqual(stream.feed(foreign_cls), foreign_cls)
        self.assertEqual(stream.feed(wrong_type), wrong_type)
        self.assertEqual(stream.feed(wrong_mode), wrong_mode)
        self.assertEqual(stream.feed(malformed), malformed)
        self.assertEqual(stream.feed(big_other[:11]) + stream.feed(big_other[11:]), big_other)
        self.assertEqual(stream.feed(own_machine), noop)
        self.assertEqual(stream.feed(foreign_machine), foreign_machine)
        self.assertEqual(stream.inserted, [])

    def test_missing_wm_class_injected_before_map_with_sequence_tracking(self):
        root = 0x100
        top = 0x00400010
        child = 0x00400011
        want_val = (APP_ID.encode() + b"\0") * 2
        injected = x11_change_prop(top, 67, 31, 8, want_val)
        stream = self._ready(roots=(root,))

        # seq 1: CreateWindow(top, root)
        # seq 2: CreateWindow(child, top)
        # seq 3: MapWindow(child) -> subwindow, no injection
        # seq 4: MapWindow(top) -> injects ChangeProperty at server seq 4, MapWindow at server seq 5
        # seq 5 (client): MapWindow(top) again -> already classed, server seq 6
        # seq 6 (client): GetInputFocus -> server seq 7
        c_top = x11_create_window(top, root)
        c_child = x11_create_window(child, top)
        m_child = x11_map_window(child)
        m_top = x11_map_window(top)
        focus = x11_get_input_focus()
        reqs = c_top + c_child + m_child + m_top + m_top + focus
        expected = c_top + c_child + m_child + injected + m_top + m_top + focus
        self.assertEqual(stream.feed(reqs), expected)
        self.assertEqual(stream.inserted, [4])

        # Verify events/replies/errors sequence translation across fragmented chunks.
        ev_stream = (
            x11_reply(3, b"pre!")                  # before insertion -> seq 3
            + x11_error(4)                         # error for inserted ChangeProperty -> dropped
            + x11_event(28, 4)                     # PropertyNotify at server seq 4 -> client seq 3
            + x11_event(19, 5)                     # MapNotify at server seq 5 -> client seq 4
            + x11_event(11, 0xbeef)                # KeymapNotify -> bytes 2..4 untouched
            + x11_event(139, 0xcafe)               # SendEvent KeymapNotify -> untouched
            + x11_xge(6, b"xge-extra-data!!")      # GenericEvent >32 bytes -> client seq 5
            + x11_reply(7, b"post-reply-data!")    # Reply >32 bytes -> client seq 6
        )
        expected_ev = (
            x11_reply(3, b"pre!")
            + x11_event(28, 3)
            + x11_event(19, 4)
            + x11_event(11, 0xbeef)
            + x11_event(139, 0xcafe)
            + x11_xge(5, b"xge-extra-data!!")
            + x11_reply(6, b"post-reply-data!")
        )
        # Feed 7 bytes at a time to exercise partial headers and extra payloads.
        got = bytearray()
        for i in range(0, len(ev_stream), 7):
            got.extend(stream.events(ev_stream[i:i + 7]))
        self.assertEqual(got, expected_ev)

        # DeleteProperty(WM_CLASS) clears classed state, so next MapWindow re-injects.
        dp = x11_delete_prop(top, 67)
        self.assertEqual(stream.feed(dp + m_top), dp + injected + m_top)
        # DestroyWindow allows the XID to be reused cleanly.
        dw = x11_destroy_window(top)
        self.assertEqual(stream.feed(dw + c_top + m_top), dw + c_top + injected + m_top)

    def _serve(self, stream, sent, seq):
        """An X server reading SENT: its replies, and its new sequence number."""
        replies, pos = b"", 0
        while pos < len(sent):
            opcode, _, size = struct.unpack_from("<BBH", sent, pos)
            pos += size * 4
            seq += 1
            if opcode == 43:
                replies += x11_reply(seq & 0xffff)
        return stream.events(replies), seq

    def test_sequence_wraparound_across_65536(self):
        # A client may leave 65535 requests unanswered, and Xlib and XCB do.
        # Ours come on top of those: only the replies to the client's own
        # requests may reach it, with the client's numbers.
        root, top = 0x100, 0x00400020
        noop = struct.pack("<BBH", 127, 0, 1)
        window = x11_create_window(top, root) + x11_map_window(top)
        for name, before, after in (("early", 0, 65532), ("late", 65532, 0), ("middle", 32000, 33532)):
            with self.subTest(window=name):
                stream = self._ready(roots=(root,))
                sent = stream.feed(noop * before + window + noop * after + x11_get_input_focus())
                got, seq = self._serve(stream, sent, 0)
                self.assertEqual(got, x11_reply(65535))
                self.assertEqual(seq, stream.server_seq)
                for expected in (0, 1):
                    got, seq = self._serve(stream, stream.feed(x11_get_input_focus()), seq)
                    self.assertEqual(got, x11_reply(expected))
                self.assertEqual(stream.inserted, [])

    def test_repeated_window_cycles_retire_acknowledged_insertions(self):
        root = 0x100
        stream = self._ready(roots=(root,))
        cycles = relay["MAX_OBJECTS"] + 500
        client_seq = 0
        server_seq = 0
        for i in range(cycles):
            wid = 0x00400001 + (i & 0xfff)
            stream.feed(x11_create_window(wid, root) + x11_map_window(wid) + x11_destroy_window(wid))
            client_seq += 3
            server_seq += 4  # Create + injected ChangeProperty + Map + Destroy
            ev = stream.events(x11_event(19, server_seq & 0xffff))
            self.assertEqual(ev, x11_event(19, client_seq & 0xffff))
        self.assertEqual(stream.inserted, [])
        self.assertEqual(stream.retired, cycles)

    def test_delayed_reply_survives_injected_wraparound(self):
        root = 0x100
        stream = self._ready(roots=(root,))
        # Client request 1 expects a reply that is delayed while subsequent
        # requests (including 2 injected ChangeProperty calls) push server_seq
        # past 65536 (client_seq = 65535, server_seq = 65537).
        stream.feed(x11_get_input_focus())  # client 1, server 1
        stream.feed(x11_create_window(0x00400001, root) + x11_map_window(0x00400001))  # server 2, ins 3, map 4
        stream.feed(x11_create_window(0x00400002, root) + x11_map_window(0x00400002))  # server 5, ins 6, map 7
        stream.server_seq += 65530  # 65530 trailing client requests -> server_seq 65537
        self.assertEqual(stream.inserted, [3, 6])
        self.assertEqual(stream.events(x11_reply(1)), x11_reply(1))
        self.assertEqual(stream.events(x11_error(3)), b"")
        self.assertEqual(stream.events(x11_event(19, 4)), x11_event(19, 3))
        self.assertEqual(stream.events(x11_event(19, 7)), x11_event(19, 5))
        self.assertEqual(stream.events(x11_reply(65537 & 0xffff)), x11_reply(65535))
        self.assertEqual(stream.inserted, [])
        self.assertEqual(stream.retired, 2)

    def test_empty_app_id_strips_client_machine_without_rewriting_wm_class(self):
        root = 0x100
        wid = 0x00400010
        foreign = 0x00600010
        stream = self._ready(roots=(root,), app_id="")
        cls = x11_change_prop(wid, 67, 31, 8, b"custom\0Custom\0")
        own_machine = x11_change_prop(wid, 36, 31, 8, b"localhost")
        foreign_machine = x11_change_prop(foreign, 36, 31, 8, b"otherhost")
        noop = struct.pack("<BBH", 127, 0, 1)
        reqs = x11_create_window(wid, root) + x11_map_window(wid) + cls + own_machine + foreign_machine
        expected = x11_create_window(wid, root) + x11_map_window(wid) + cls + noop + foreign_machine
        self.assertEqual(stream.feed(reqs), expected)
        self.assertEqual(stream.inserted, [])

    def test_cross_connection_window_owned_by_same_sandbox(self):
        scope = relay["X11Scope"]()
        conn_a = self._ready(base=0x00400000, mask=0x001fffff, scope=scope)
        conn_b = self._ready(base=0x00600000, mask=0x001fffff, scope=scope)
        win_a = 0x00400005
        old_cls = x11_change_prop(win_a, 67, 31, 8, b"a\0A\0")
        new_cls = x11_change_prop(win_a, 67, 31, 8, (APP_ID.encode() + b"\0") * 2)
        self.assertEqual(conn_b.feed(old_cls), new_cls)
        conn_a.close()
        self.assertEqual(conn_b.feed(old_cls), old_cls)

    def test_malformed_x11_requests_rejected(self):
        with self.assertRaises(ValueError):
            relay["X11Requests"](APP_ID).feed(b"x" + bytes(11))
        stream = self._ready()
        with self.assertRaises(ValueError):
            stream.feed(struct.pack("<BBHI", 18, 0, 0, 1))

    def test_x11_descriptors_survive_both_directions(self):
        for outbound in (True, False):
            with self.subTest(outbound=outbound), tempfile.TemporaryFile() as file:
                file.write(b"dmabuf!")
                file.flush()
                stream = self._ready()
                payload = x11_get_input_focus() if outbound else x11_reply(1, b"abcd")
                transform = stream.feed if outbound else stream.events
                source, incoming = socket.socketpair()
                outgoing, target = socket.socketpair()
                with source, incoming, outgoing, target:
                    target.settimeout(3)
                    worker = threading.Thread(target=relay["relay"], args=(incoming, outgoing, transform),
                                              daemon=True)
                    worker.start()
                    socket.send_fds(source, [payload[:2]], [file.fileno()])
                    source.sendall(payload[2:])
                    data, fds, _, _ = socket.recv_fds(target, 4096, 4)
                    try:
                        self.assertEqual(len(fds), 1)
                        self.assertEqual(os.pread(fds[0], 7, 0), b"dmabuf!")
                    finally:
                        for fd in fds:
                            os.close(fd)
                    source.shutdown(socket.SHUT_WR)
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(data + target.recv(4096), payload)

    def test_x11_listener_end_to_end_and_bind_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            host_sock = tmp + "/host-X0"
            listen_sock = tmp + "/listen-X0"
            root = 0x100
            wid = 0x00400001
            want_val = (APP_ID.encode() + b"\0") * 2
            setup_req = x11_setup_req()
            setup_rep = x11_setup_reply(roots=(root,))
            create_req = x11_create_window(wid, root)
            map_req = x11_map_window(wid)
            injected_req = x11_change_prop(wid, 67, 31, 8, want_val)
            client_script = """
import socket, struct, sys
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
s.sendall(bytes.fromhex(sys.argv[2]))
rep = s.recv(len(bytes.fromhex(sys.argv[3])), socket.MSG_WAITALL)
assert rep == bytes.fromhex(sys.argv[3])
s.sendall(bytes.fromhex(sys.argv[4]))
ev = s.recv(32, socket.MSG_WAITALL)
# MapWindow was client seq 2; server saw injected ChangeProperty at 2 and MapWindow at 3.
assert struct.unpack_from('<H', ev, 2)[0] == 2, ev.hex()
sys.exit(29)
"""
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(host_sock)
                server.listen()
                server.settimeout(5)
                with subprocess.Popen(
                    [sys.executable, "-I", HELPER, "x11", host_sock, listen_sock, APP_ID,
                     sys.executable, "-c", client_script, listen_sock,
                     setup_req.hex(), setup_rep.hex(), (create_req + map_req).hex()],
                ) as proc:
                    try:
                        with server.accept()[0] as peer:
                            peer.settimeout(3)
                            self.assertEqual(peer.recv(len(setup_req), socket.MSG_WAITALL), setup_req)
                            peer.sendall(setup_rep)
                            expected = create_req + injected_req + map_req
                            self.assertEqual(peer.recv(len(expected), socket.MSG_WAITALL), expected)
                            peer.sendall(x11_event(19, 3))
                        self.assertEqual(proc.wait(timeout=5), 29)
                    finally:
                        if proc.poll() is None:
                            proc.kill()

            # Existing path causes bind to fail; fallback runs the command anyway.
            fallback_sock = tmp + "/occupied-X0"
            Path(fallback_sock).write_text("busy")
            res = subprocess.run(
                [sys.executable, "-I", HELPER, "x11", host_sock, fallback_sock, APP_ID,
                 "/bin/sh", "-c", "grep SigIgn /proc/self/status; exit 13"],
                capture_output=True, text=True, timeout=5,
            )
            ignored = int(res.stdout.split()[1], 16)
            for sig in (signal.SIGPIPE, signal.SIGXFSZ):
                self.assertFalse(ignored & 1 << sig - 1, sig)
            self.assertEqual(res.returncode, 13)
            self.assertIn("using the original display", res.stderr)


if __name__ == "__main__":
    unittest.main()
