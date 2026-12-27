"""dri3_open_probe.py [--pixmap] DISPLAY_SOCKET: ask the X server for a GPU descriptor.

DRI3Open makes the X server open its render node and pass the descriptor
over the connection. A sandbox that denies /dev/dri by path does not see
that: the descriptor was opened outside it. Under xwayland-no-glamor there is
no DRI3; under xwayland-dri3-filter Open alone is refused. Prints what came
back and whether a DRM ioctl works on it.

--pixmap asks for a pixmap's buffer instead, as a program does that uses
another's window as a texture: the one way Xwayland itself sends GPU buffers.
It paints a pixmap, has the server send its buffer (BufferFromPixmap, and
BuffersFromPixmap of DRI3 1.2), gives that back as a second pixmap, and
compares the two. Then it paints the second: when that shows in the first,
what came over the connection was the buffer itself, whole and usable.
"""
import array
import fcntl
import os
import socket
import struct
import sys


def recv_exact(sock, n, fds):
    data = b""
    while len(data) < n:
        msg, anc, _, _ = sock.recvmsg(n - len(data), socket.CMSG_SPACE(4 * 4))
        if not msg:
            raise EOFError("X server closed the connection")
        for level, kind, payload in anc:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds.extend(struct.unpack(f"{len(payload) // 4}i", payload[:len(payload) // 4 * 4]))
        data += msg
    return data


MAX_REPLY = 64 << 20


class XError(RuntimeError):
    def __init__(self, code):
        super().__init__(f"X error {code}")
        self.code = code


def extra_size(head):
    size = struct.unpack("<I", head[4:8])[0] * 4
    if size > MAX_REPLY:
        raise RuntimeError("X server sent an oversized reply")
    return size


def reply(sock, fds):
    while True:
        head = recv_exact(sock, 32, fds)
        kind = head[0] & 0x7F
        if kind == 0:
            raise XError(head[1])
        if kind == 1:
            return head + recv_exact(sock, extra_size(head), fds)
        # XGE GenericEvent (type 35) carries an extra 4-byte length field.
        if kind == 35:
            extra = extra_size(head)
            if extra:
                recv_exact(sock, extra, fds)
        # other events are fixed 32 bytes: skip


def pad(b):
    return b + b"\0" * (-len(b) % 4)


def connect(path, timeout=None):
    """A connection, the start of its resource IDs, the root window and its depth."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(path)
    sock.sendall(struct.pack("<BxHHHHxx", ord("l"), 11, 0, 0, 0))
    fds = []
    head = recv_exact(sock, 8, fds)
    if head[0] != 1:
        sys.exit(f"connection refused by the X server (status {head[0]})")
    setup = recv_exact(sock, struct.unpack("<H", head[6:8])[0] * 4, fds)
    vendor_len, = struct.unpack("<H", setup[16:18])
    formats = setup[21]
    screen = 32 + vendor_len + (-vendor_len % 4) + 8 * formats
    root, = struct.unpack("<I", setup[screen:screen + 4])
    base, = struct.unpack("<I", setup[4:8])
    return sock, base, root, setup[screen + 38]


def dri3(sock):
    """DRI3's request number and version, or None where it is not offered."""
    fds = []
    name = b"DRI3"
    sock.sendall(struct.pack("<BxHHxx", 98, 2 + len(pad(name)) // 4, len(name)) + pad(name))
    r = reply(sock, fds)
    if not r[8]:
        return None, None
    opcode = r[9]
    sock.sendall(struct.pack("<BBHII", opcode, 0, 3, 1, 2))  # QueryVersion 1.2
    return opcode, struct.unpack("<II", reply(sock, fds)[8:16])


def open_node(path):
    sock, _, root, _ = connect(path)
    opcode, _ = dri3(sock)
    if opcode is None:
        print("DRI3: not offered by this X server")
        return
    fds = []
    sock.sendall(struct.pack("<BBHII", opcode, 1, 3, root, 0))  # Open
    try:
        reply(sock, fds)
    except RuntimeError as e:
        print(f"DRI3Open refused: {e}")
        return
    if not fds:
        print("DRI3Open: reply without a descriptor")
        return
    fd = fds[0]
    target = os.readlink(f"/proc/self/fd/{fd}")
    buf = bytearray(64)
    try:
        fcntl.ioctl(fd, 0xC0406400, buf)  # DRM_IOCTL_VERSION
        name_len, = struct.unpack("=Q", buf[16:24])
        usable = f"DRM ioctls work on it (driver name length {name_len})"
    except OSError as e:
        usable = f"DRM ioctl refused: {e.strerror}"
    print(f"DRI3Open: got a descriptor for {target}; {usable}")


SIZE = 256


def paint(sock, drawable, gc, rectangles):
    """Fill (colour, x, y, width, height) each."""
    for colour, *where in rectangles:
        sock.sendall(struct.pack("<BxHIII", 56, 4, gc, 1 << 2, colour))         # ChangeGC
        sock.sendall(struct.pack("<BxHIIhhHH", 70, 5, drawable, gc, *where))    # PolyFillRectangle


def pixels(sock, drawable):
    """What DRAWABLE shows, without the byte of each pixel that means nothing."""
    sock.sendall(struct.pack("<BBHIhhHHI", 73, 2, 5, drawable, 0, 0, SIZE, SIZE, 0xFFFFFFFF))
    data = bytearray(reply(sock, [])[32:])
    data[3::4] = bytes(len(data[3::4]))
    return bytes(data)


def round_trip(path, several):
    """Get a pixmap's buffer and give it back; says how that went."""
    sock, base, root, depth = connect(path)
    opcode, version = dri3(sock)
    if opcode is None:
        return "DRI3 is not offered by this X server"
    if several and version < (1, 2):
        return "not in this server's DRI3 {}.{}".format(*version)
    if depth not in (24, 32):
        return f"not tried on a screen of depth {depth}"
    first, second, gc = base, base + 1, base + 2
    sock.sendall(struct.pack("<BBHIIHH", 53, depth, 4, first, root, SIZE, SIZE))     # CreatePixmap
    sock.sendall(struct.pack("<BxHIII", 55, 4, gc, first, 0))                        # CreateGC
    paint(sock, first, gc, [(0x203040, 0, 0, SIZE, SIZE)] + [
        (0x10305 * n * 7 & 0xFFFFFF, n * 11, n * 7, 40, 30) for n in range(1, 20)])
    painted = pixels(sock, first)
    if len(set(painted[i:i + 4] for i in range(0, len(painted), 4))) < 10:
        return "the pixmap was not painted, so there is nothing to compare"

    fds = []
    sock.sendall(struct.pack("<BBHI", opcode, 8 if several else 3, 2, first))
    r = reply(sock, fds)
    if not fds or len(fds) != r[1]:
        return f"the reply names {r[1]} descriptors and brought {len(fds)}"
    kinds = {os.readlink(f"/proc/self/fd/{fd}") for fd in fds}
    if not all(kind.startswith("/dmabuf") for kind in kinds):
        return f"got something that is no dma-buf: {sorted(kinds)}"
    if several:
        width, height, modifier, d, bpp = struct.unpack("<HH4xQBB", r[8:26])
        layout = struct.unpack(f"<{2 * len(fds)}I", r[32:32 + 8 * len(fds)])
        planes = list(zip(layout[:len(fds)], layout[len(fds):])) + [(0, 0)] * (4 - len(fds))
        request = struct.pack("<BBHIIB3xHH8IBB2xQ", opcode, 7, 16, second, root, len(fds), width,
                              height, *(n for plane in planes for n in plane), d, bpp, modifier)
        got = f"{len(fds)} dma-buf, modifier {modifier:#x}"
    else:
        size, width, height, stride, d, bpp = struct.unpack("<IHHHBB", r[8:20])
        request = struct.pack("<BBHIIIHHHBB", opcode, 2, 6, second, root, size, width, height,
                              stride, d, bpp)
        got = "1 dma-buf"
    sock.sendmsg([request], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))])
    try:
        back = pixels(sock, second)
    except RuntimeError as e:
        return f"{got}, which the server did not take back: {e}"
    if back != painted:
        return f"{got}, but it shows something else than the pixmap"
    paint(sock, second, gc, [(0xFFFFFF, 50, 60, 70, 80)])
    changed = pixels(sock, second)
    if changed == painted or pixels(sock, first) != changed:
        return f"{got}, but it is a copy: painting it does not change the pixmap"
    return f"OK, {got}: the same pixels, and shared with the server"


def main():
    if sys.argv[1] != "--pixmap":
        open_node(sys.argv[1])
        return
    for name, several in (("BufferFromPixmap", False), ("BuffersFromPixmap", True)):
        try:
            result = round_trip(sys.argv[2], several)
        except RuntimeError as e:
            result = f"refused: {e}"
        except (EOFError, ConnectionError) as e:
            result = f"the connection was closed: {e}"
        print(f"{name}: {result}")


if __name__ == "__main__":
    main()
